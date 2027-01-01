import contextlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import time
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import connection
from django.test import override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from cases.models import TransportOrganization
from data_manager import rejection_reasons as rr
from data_manager.models import (
    FeedSubmission,
    FeedSubmissionHistory,
    RealtimeEndpointRT,
    RealtimeSubmission,
    RealtimeSubmissionHistory,
    StaticFeedEntry,
)
from data_manager.tasks import validate_gtfs_feed_task

pytestmark = pytest.mark.django_db


def gtfs_rt_feed_bytes(version: str = '2.0', entities: tuple[str, ...] = ()) -> bytes:
    """A minimal but genuinely valid serialized GTFS-RT FeedMessage.

    ``entities`` adds one entity per FeedEntity field named (``trip_update``,
    ``vehicle`` or ``alert``).
    """
    from google.transit import gtfs_realtime_pb2

    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = version
    for number, field in enumerate(entities):
        entity = message.entity.add(id=str(number))
        if field == 'trip_update':
            entity.trip_update.trip.trip_id = 't1'
        elif field == 'vehicle':
            entity.vehicle.position.latitude = 50.28
            entity.vehicle.position.longitude = 19.56
        else:
            entity.alert.header_text.translation.add(text='x')
    return message.SerializeToString()


def fake_download(body: bytes, status_code: int = 200):
    """Stand-in for net_security.safe_download (context manager + stream)."""
    import io
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    @contextmanager
    def _cm(*args, **kwargs):
        response = MagicMock()
        response.status_code = status_code
        response.headers = {}
        response.content = body
        response.raise_for_status = MagicMock()
        yield response, io.BytesIO(body)

    return _cm


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def admin_user():
    user = get_user_model()
    return user.objects.create_superuser('admin', 'admin@example.com', 'password')


@pytest.fixture
def normal_user():
    user = get_user_model()
    created = user.objects.create_user('user', 'user@example.com', 'password')
    group, _ = Group.objects.get_or_create(name='DataProvider')
    created.groups.add(group)
    return created


@pytest.fixture
def helper_user():
    user = get_user_model().objects.create_user('helper', 'helper@example.com', 'password')
    group, _ = Group.objects.get_or_create(name='Helper')
    user.groups.add(group)
    return user


@pytest.fixture
def org(normal_user, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return TransportOrganization.objects.create(
        region="Test Region", transport_organization="Test Org"
    )


def _mock_docker_from_env(error_count: int, runs: list | None = None):
    """Simulate gtfs-validator container writing report.json (no Docker socket required).

    Pass ``runs`` to collect the image and options of each containers.run() call.
    """

    class _Containers:
        def run(self, image, command, volumes, **kwargs):
            if runs is not None:
                runs.append({'image': image, **kwargs})
            output_host_dir = next(
                host for host, spec in volumes.items() if spec.get('bind') == '/output'
            )
            os.makedirs(output_host_dir, exist_ok=True)
            notices = []
            if error_count:
                notices.append(
                    {
                        'severity': 'ERROR',
                        'totalNotices': error_count,
                        'code': 'test_validation_error',
                    }
                )
            payload = {
                'summary': {'errorCount': error_count},
                'notices': notices,
            }
            with open(os.path.join(output_host_dir, 'report.json'), 'w', encoding='utf-8') as fh:
                json.dump(payload, fh)
            container = MagicMock()
            container.wait.return_value = {'StatusCode': 0}
            return container

    class _DockerClient:
        containers = _Containers()
        api = MagicMock()

    return lambda: _DockerClient()


def test_gtfs_upload_flow_correct(api_client, admin_user, normal_user, org):
    # 1. User uploads GTFS
    api_client.force_authenticate(user=normal_user)

    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')

    upload_url = '/api/data_manager/feed-submissions/'
    payload = {
        'transport_organization': str(org.id),
        'data_type': 'gtfs',
        'name': 'Test GTFS Upload Correct',
        'static_entry.file': open(gtfs_path, 'rb'),
        'static_entry.is_original': False,
    }
    response = api_client.post(upload_url, payload, format='multipart')
    assert response.status_code == 201, response.data

    submission_id = response.data['id']
    submission = FeedSubmission.objects.get(id=submission_id)

    assert submission.current_stage == 2, f"Expected stage 2, got {submission.current_stage}"

    static_entry = StaticFeedEntry.objects.get(submission=submission)

    # 2. Run actual validation using Celery and Docker
    with override_settings(
        CELERY_TASK_ALWAYS_EAGER=True,
        CELERY_TASK_EAGER_PROPAGATES=True,
        HOST_MEDIA_ROOT=str(settings.MEDIA_ROOT),
    ):
        with patch('docker.from_env', _mock_docker_from_env(0)):
            validate_gtfs_feed_task.delay(static_entry.id)
        static_entry.refresh_from_db()
        assert hasattr(static_entry, 'validation_report'), (
            f"Validation report was not created for {static_entry.id}"
        )
        assert static_entry.validation_report.error_count == 0, (
            f"Expected no errors in the valid GTFS feed, but got {static_entry.validation_report.error_count}"
        )
        assert static_entry.validation_status == StaticFeedEntry.VALIDATION_VALID

    submission.refresh_from_db()
    assert submission.current_stage == 3, (
        f"Expected stage 3 (valid), got {submission.current_stage}"
    )

    # 3. Admin accepts the feed (publish)
    api_client.force_authenticate(user=admin_user)
    promote_url = f'/api/data_manager/feed-submissions/{submission_id}/'
    response = api_client.patch(promote_url, {'stage': 4})
    assert response.status_code in [200, 204], response.data

    submission.refresh_from_db()
    assert submission.current_stage == 4, f"Expected stage 4, got {submission.current_stage}"

    # 4. Check if it's visible on the /feeds/ endpoint.
    # The list view returns ORGANIZATIONS (with aggregated feed types); the
    # detail view nests the published feed submissions themselves.
    feeds_url = '/api/data_manager/feeds/'
    response = api_client.get(feeds_url)
    assert response.status_code == 200

    results = response.data if isinstance(response.data, list) else response.data.get('results', [])
    org_row = next((row for row in results if row['id'] == org.id), None)
    assert org_row is not None, "Organization not found in /feeds/ endpoint after reaching stage 4"
    assert 'gtfs' in org_row['static_types'], (
        "Published GTFS feed not reflected in organization static_types"
    )

    response = api_client.get(f'{feeds_url}{org.id}/')
    assert response.status_code == 200
    nested_feed_ids = [f['id'] for f in response.data['feeds']]
    assert submission_id in nested_feed_ids, (
        "Feed not found in organization detail after reaching stage 4"
    )


def test_validation_container_uses_configured_image_user_and_limits(normal_user, org, settings):
    settings.GTFS_VALIDATOR_IMAGE = 'registry.example.org/gtfs-validator:9.9.9'
    settings.HOST_MEDIA_ROOT = str(settings.MEDIA_ROOT)
    settings.GTFS_VALIDATOR_UID = '1234'
    settings.GTFS_VALIDATOR_GID = '5678'
    settings.GTFS_VALIDATOR_MEM_LIMIT = '1g'
    settings.GTFS_VALIDATOR_PIDS_LIMIT = 64
    settings.GTFS_VALIDATOR_NANO_CPUS = 500_000_000
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Configured validator image',
    )
    with patch('data_manager.signals.validate_gtfs_feed_task.delay'):
        entry = StaticFeedEntry.objects.create(
            submission=submission,
            file=ContentFile(b'PK\x03\x04data', name='feed.zip'),
        )

    runs = []
    with patch('docker.from_env', _mock_docker_from_env(0, runs)):
        validate_gtfs_feed_task(entry.id)

    assert len(runs) == 1
    assert runs[0]['image'] == 'registry.example.org/gtfs-validator:9.9.9'
    assert runs[0]['user'] == '1234:5678'
    assert runs[0]['mem_limit'] == '1g'
    # The heap follows the limit: three quarters of it.
    assert runs[0]['environment'] == {'JAVA_TOOL_OPTIONS': '-Xmx768m -XX:+ExitOnOutOfMemoryError'}
    assert runs[0]['pids_limit'] == 64
    assert runs[0]['nano_cpus'] == 500_000_000


def test_gtfs_upload_flow_wrong(api_client, normal_user, org):
    # 1. User uploads INVALID GTFS
    api_client.force_authenticate(user=normal_user)

    gtfs_wrong = os.path.join(os.path.dirname(__file__), 'GTFS_wrong.zip')

    upload_url = '/api/data_manager/feed-submissions/'
    payload = {
        'transport_organization': str(org.id),
        'data_type': 'gtfs',
        'name': 'Test GTFS Upload Wrong',
        'static_entry.file': open(gtfs_wrong, 'rb'),
        'static_entry.is_original': False,
    }
    response = api_client.post(upload_url, payload, format='multipart')
    assert response.status_code == 201, response.data

    submission_id = response.data['id']
    submission = FeedSubmission.objects.get(id=submission_id)

    assert submission.current_stage == 2, f"Expected stage 2, got {submission.current_stage}"

    static_entry = StaticFeedEntry.objects.get(submission=submission)

    # 2. Run validation which should fail and move back to step 1 (needs changes)
    with override_settings(
        CELERY_TASK_ALWAYS_EAGER=True,
        CELERY_TASK_EAGER_PROPAGATES=True,
        HOST_MEDIA_ROOT=str(settings.MEDIA_ROOT),
    ):
        with patch('docker.from_env', _mock_docker_from_env(3)):
            validate_gtfs_feed_task.delay(static_entry.id)
        static_entry.refresh_from_db()
        assert hasattr(static_entry, 'validation_report'), (
            f"Validation report was not created for {static_entry.id}"
        )
        assert static_entry.validation_report.error_count > 0, (
            "Expected errors to be found in the invalid GTFS feed"
        )
        assert static_entry.validation_status == StaticFeedEntry.VALIDATION_INVALID

    submission.refresh_from_db()
    assert submission.current_stage == 1, (
        f"Expected stage 1 (rejected), got {submission.current_stage}"
    )

    rejected = FeedSubmissionHistory.objects.filter(
        submission=submission, event_type=FeedSubmissionHistory.EVENT_REJECTED
    ).first()
    assert rejected is not None
    assert rejected.cause == ''
    assert rejected.reasons[0]['code'] == rr.GTFS_FEED_INVALID


def test_jwt_token_obtain_and_refresh(api_client, normal_user):
    normal_user.first_name = 'Jan'
    normal_user.last_name = 'Kowalski'
    normal_user.save(update_fields=['first_name', 'last_name'])

    response = api_client.post(
        '/api/auth/token/',
        {'username': normal_user.username, 'password': 'password'},
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['access']
    assert response.data['refresh']

    access = AccessToken(response.data['access'])
    assert 'roles' in access
    assert isinstance(access['roles'], list)
    assert 'DataProvider' in access['roles']
    assert access['first_name'] == 'Jan'
    assert access['last_name'] == 'Kowalski'

    refresh_response = api_client.post(
        '/api/auth/token/refresh/',
        {'refresh': response.data['refresh']},
        format='json',
    )
    assert refresh_response.status_code == 200, refresh_response.data
    assert refresh_response.data['access']

    refreshed_access = AccessToken(refresh_response.data['access'])
    assert 'roles' in refreshed_access
    assert 'DataProvider' in refreshed_access['roles']
    assert refreshed_access['first_name'] == 'Jan'
    assert refreshed_access['last_name'] == 'Kowalski'


def test_data_provider_cannot_confirm_feed(api_client, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Needs helper confirmation',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )

    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/', {'stage': 4}
    )
    assert response.status_code == 403


def test_patch_feed_submission_keeps_url_when_json_sends_empty_url_and_null_file(
    api_client,
    normal_user,
    org,
):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='URL feed',
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/gtfs.zip',
        download_time_1=time(12, 0, 0),
        license='Old',
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'name': 'Renamed',
            'static_entry': {
                'url': '',
                'file': None,
                'license': 'MIT',
            },
        },
        format='json',
    )
    assert response.status_code == 200, response.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.url == 'https://example.com/gtfs.zip'
    assert entry.license == 'MIT'


def test_patch_feed_submission_keeps_file_when_json_sends_empty_url_and_null_file(
    api_client,
    normal_user,
    org,
    settings,
    tmp_path,
):
    settings.MEDIA_ROOT = tmp_path
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='File feed',
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'pk', name='feed.zip'),
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry': {'url': '', 'file': None},
        },
        format='json',
    )
    assert response.status_code == 200, response.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.file.name
    assert 'feed.zip' in entry.file.name


def test_static_entry_hide_original_without_auth_passes_validation(normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Proxy no auth',
    )
    entry = StaticFeedEntry(
        submission=submission,
        url='https://example.com/gtfs.zip',
        hide_original=True,
        download_time_1=time(10, 30, 0),
    )
    entry.full_clean()
    entry.save()


def test_owner_restricted_patch_after_stage_3(api_client, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Verified feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/gtfs.zip',
        download_time_1=time(8, 0, 0),
        download_time_2=time(20, 0, 0),
        license='Old',
        auth_type='api_key',
        auth_value='secret',
    )
    api_client.force_authenticate(user=normal_user)

    bad = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry': {
                'url': 'https://example.com/other.zip',
                'license': 'MIT',
            },
        },
        format='json',
    )
    assert bad.status_code == 400, bad.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.url == 'https://example.com/gtfs.zip'

    bad_name = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'name': 'Illegal rename'},
        format='json',
    )
    assert bad_name.status_code == 400, bad_name.data

    ok = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'note': 'User note',
            'static_entry': {
                'license': 'CC-BY-4.0',
                'download_time_1': '07:15:00',
                'download_time_2': None,
            },
        },
        format='json',
    )
    assert ok.status_code == 200, ok.data
    entry.refresh_from_db()
    submission.refresh_from_db()
    assert submission.name == 'Verified feed'
    assert submission.note == 'User note'
    assert entry.license == 'CC-BY-4.0'
    assert entry.download_time_1 == time(7, 15, 0)
    assert entry.download_time_2 is None
    assert entry.auth_type == 'api_key'
    assert entry.auth_value == 'secret'


def test_provider_cannot_change_is_original_after_stage_1(api_client, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Verified feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/gtfs.zip',
        download_time_1=time(8, 0, 0),
        license='Old',
        is_original=True,
        hide_original=False,
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry': {
                'is_original': False,
                'hide_original': True,
                'license': 'MIT',
            },
        },
        format='json',
    )
    assert response.status_code == 400, response.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.is_original is True
    assert entry.hide_original is False


def test_owner_realtime_restricted_after_stage_2(api_client, normal_user, org):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='GBFS org',
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.com/gbfs.json',
        interval=60,
        hide_original=False,
        is_original=True,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    api_client.force_authenticate(user=normal_user)

    bad = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {
            'endpoints': [
                {
                    'endpoint_type': 'gbfs',
                    'url': 'https://example.com/other.json',
                    'interval': 60,
                    'hide_original': False,
                    'is_original': True,
                }
            ],
        },
        format='json',
    )
    assert bad.status_code == 400, bad.data

    bad_name = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'name': 'New name'},
        format='json',
    )
    assert bad_name.status_code == 400, bad_name.data

    ok = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {
            'note': 'note',
            'license': 'CC0',
            'endpoints': [{'endpoint_type': 'gbfs', 'interval': 120}],
        },
        format='json',
    )
    assert ok.status_code == 200, ok.data
    rts.refresh_from_db()
    ep = rts.endpoints.get(endpoint_type='gbfs')
    assert ep.interval == 120
    assert ep.url == 'https://example.com/gbfs.json'
    assert rts.name == 'GBFS org'
    assert rts.license == 'CC0'

    too_short = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'endpoints': [{'endpoint_type': 'gbfs', 'interval': 4}]},
        format='json',
    )
    assert too_short.status_code == 400, too_short.data
    assert too_short.data['endpoints'][0]['interval'][0].code == 'realtime.interval_too_short'


def test_owner_realtime_restricted_cannot_change_hide_or_original(api_client, normal_user, org):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.com/gbfs.json',
        interval=60,
        hide_original=False,
        is_original=True,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {
            'endpoints': [
                {
                    'endpoint_type': 'gbfs',
                    'url': 'https://example.com/gbfs.json',
                    'interval': 60,
                    'hide_original': True,
                    'is_original': False,
                }
            ],
        },
        format='json',
    )
    assert response.status_code == 400, response.data
    ep = rts.endpoints.get(endpoint_type='gbfs')
    ep.refresh_from_db()
    assert ep.hide_original is False
    assert ep.is_original is True


def test_owner_realtime_full_edit_at_stage_1(api_client, normal_user, org):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.com/a.json',
        interval=60,
        hide_original=False,
        is_original=False,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {
            'endpoints': [
                {
                    'endpoint_type': 'gbfs',
                    'url': 'https://example.com/b.json',
                    'interval': 90,
                    'hide_original': False,
                    'is_original': False,
                }
            ],
        },
        format='json',
    )
    assert response.status_code == 200, response.data
    ep = rts.endpoints.get(endpoint_type='gbfs')
    ep.refresh_from_db()
    assert ep.url == 'https://example.com/b.json'
    assert ep.interval == 90


def test_helper_patch_only_rejection_cause(api_client, helper_user, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Awaiting review',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_UPLOADED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    api_client.force_authenticate(user=helper_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'rejection_cause': 'Missing required files.'},
        format='json',
    )
    assert response.status_code == 200, response.data
    submission.refresh_from_db()
    assert submission.is_rejected is True


def test_helper_cannot_patch_feed_content(api_client, helper_user, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='No helper edit',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_UPLOADED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    api_client.force_authenticate(user=helper_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'note': 'Helper note'},
        format='json',
    )
    assert response.status_code == 403, response.data


def test_helper_cannot_change_url_at_stage_3(api_client, helper_user, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Helper cannot edit source',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/a.zip',
        download_time_1=time(8, 0, 0),
    )
    api_client.force_authenticate(user=helper_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'static_entry': {'url': 'https://example.com/b.zip'}},
        format='json',
    )
    assert response.status_code == 403, response.data


def test_helper_cannot_change_realtime_url_at_stage_2(api_client, helper_user, normal_user, org):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='GBFS',
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.com/a.json',
        interval=60,
    )
    api_client.force_authenticate(user=helper_user)
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {
            'endpoints': [
                {
                    'endpoint_type': 'gbfs',
                    'url': 'https://example.com/b.json',
                    'interval': 60,
                }
            ],
        },
        format='json',
    )
    assert response.status_code == 403, response.data


@pytest.fixture
def admin_role_user():
    user = get_user_model().objects.create_user('adminrole', 'adminrole@example.com', 'password')
    group, _ = Group.objects.get_or_create(name='Admin')
    user.groups.add(group)
    return user


def test_admin_role_can_change_url_at_stage_3(api_client, admin_role_user, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Admin role may edit source',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/a.zip',
        download_time_1=time(8, 0, 0),
    )
    api_client.force_authenticate(user=admin_role_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'static_entry': {'url': 'https://example.com/b.zip'}},
        format='json',
    )
    assert response.status_code == 200, response.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.url == 'https://example.com/b.zip'


def test_superuser_without_admin_role_cannot_change_url_at_stage_3(
    api_client,
    admin_user,
    normal_user,
    org,
):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Superuser not Admin role',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/a.zip',
        download_time_1=time(8, 0, 0),
    )
    api_client.force_authenticate(user=admin_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'static_entry': {'url': 'https://example.com/b.zip'}},
        format='json',
    )
    assert response.status_code == 400, response.data


def test_owner_cannot_change_url_at_stage_2(api_client, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Pre-verify',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_UPLOADED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/a.zip',
        download_time_1=time(6, 0, 0),
    )
    api_client.force_authenticate(user=normal_user)
    bad = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry': {
                'url': 'https://example.com/b.zip',
                'download_time_1': '06:30:00',
            },
        },
        format='json',
    )
    assert bad.status_code == 400, bad.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.url == 'https://example.com/a.zip'

    ok = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry': {
                'download_time_1': '06:30:00',
            },
        },
        format='json',
    )
    assert ok.status_code == 200, ok.data
    entry.refresh_from_db()
    assert entry.download_time_1 == time(6, 30, 0)


def test_owner_cannot_change_file_at_stage_2(api_client, normal_user, org, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='File feed locked',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_UPLOADED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'original', name='feed.zip'),
    )
    api_client.force_authenticate(user=normal_user)
    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')
    bad = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {
            'static_entry.file': open(gtfs_path, 'rb'),
            'static_entry.license': 'MIT',
        },
        format='multipart',
    )
    assert bad.status_code == 400, bad.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert 'feed.zip' in entry.file.name


def test_owner_can_change_file_when_rejected(
    api_client, normal_user, org, settings, tmp_path, django_capture_on_commit_callbacks
):
    settings.MEDIA_ROOT = tmp_path
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Rejected file feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_REJECTED,
        stage_before=2,
        stage_after=1,
        cause='invalid feed',
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'wrong', name='wrong.zip'),
    )
    api_client.force_authenticate(user=normal_user)
    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')
    with patch('data_manager.signals.validate_gtfs_feed_task.delay') as delay_mock:
        with django_capture_on_commit_callbacks(execute=True):
            ok = api_client.patch(
                f'/api/data_manager/feed-submissions/{submission.id}/',
                {'static_entry.file': open(gtfs_path, 'rb')},
                format='multipart',
            )
    assert ok.status_code == 200, ok.data
    entry = StaticFeedEntry.objects.get(submission=submission)
    # Once: the file signal and the view's resubmission restart must not both
    # queue it (two validator containers for one entry).
    delay_mock.assert_called_once_with(entry.id)
    assert entry.file.name.endswith('.zip')
    assert 'wrong.zip' not in entry.file.name


def test_resubmit_clears_is_rejected(api_client, normal_user, org, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Resubmit after reject',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_REJECTED,
        stage_before=2,
        stage_after=1,
        cause='fix required',
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=submission,
        url='https://example.com/old.zip',
        download_time_1=time(8, 0, 0),
    )
    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.signals.validate_gtfs_feed_task.delay'):
        response = api_client.patch(
            f'/api/data_manager/feed-submissions/{submission.id}/',
            {
                'static_entry': {
                    'url': 'https://example.com/new.zip',
                    'download_time_1': '09:00:00',
                },
            },
            format='json',
        )
    assert response.status_code == 200, response.data
    # The response reflects the resubmission, not the rejected state before it.
    assert response.data['is_rejected'] is False
    assert response.data['current_stage'] == 2
    submission.refresh_from_db()
    assert submission.is_rejected is False
    assert submission.rejection_cause is None
    assert submission.current_stage == 2
    entry = StaticFeedEntry.objects.get(submission=submission)
    assert entry.url == 'https://example.com/new.zip'


def test_validate_gtfs_task_uses_feeds_queue():
    assert settings.CELERY_TASK_ROUTES['data_manager.validate_gtfs_feed']['queue'] == 'feeds'


@pytest.mark.parametrize(
    ('task', 'queue'),
    [
        ('data_manager.fetch_realtime_endpoint', 'realtime'),
        ('data_manager.validate_realtime_submission', 'realtime'),
        ('data_manager.bootstrap_realtime_tasks', 'default'),
        ('data_manager.refresh_static_feeds', 'default'),
    ],
)
def test_realtime_fetches_do_not_share_the_dispatchers_queue(task, queue):
    """Up to 90 s per realtime job must not delay the dispatchers (issue #47)."""
    from OtwarteDaneTransportowe.celery import app

    assert app.amqp.router.route({}, task)['queue'].name == queue


def test_beat_dispatchers_do_not_wait_behind_feeds_jobs():
    # The feeds worker runs one long job at a time (validation/download up to
    # ~10 min); the static dispatcher only catches up 10 minutes, so it must
    # never be queued behind those jobs.
    for name in (
        'refresh-static-feeds',
        'bootstrap-realtime-tasks',
        'retry-stuck-realtime-verifications',
    ):
        assert settings.CELERY_BEAT_SCHEDULE[name]['options']['queue'] == 'default'


def test_patch_feed_submission_static_entry_without_source_returns_400(
    api_client,
    normal_user,
    org,
):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='No entry yet',
    )
    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'static_entry': {'license': 'MIT'}},
        format='json',
    )
    assert response.status_code == 400
    assert 'static_entry' in response.data


def test_helper_can_confirm_feed_but_cannot_create_feed(api_client, helper_user, normal_user, org):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Ready for helper confirmation',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )

    api_client.force_authenticate(user=helper_user)
    create_response = api_client.post(
        '/api/data_manager/feed-submissions/',
        {'transport_organization': str(org.id), 'data_type': 'gtfs', 'name': 'Helper upload'},
    )
    assert create_response.status_code == 403

    confirm_response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/', {'stage': 4}
    )
    assert confirm_response.status_code == 200, confirm_response.data
    submission.refresh_from_db()
    assert submission.current_stage == 4


def test_user_submissions_endpoint_combines_static_and_realtime(api_client, normal_user, org):
    other_user = get_user_model().objects.create_user('other', 'other@example.com', 'password')
    group, _ = Group.objects.get_or_create(name='DataProvider')
    other_user.groups.add(group)

    static_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Own static feed',
    )
    realtime_submission = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='Own realtime feed',
    )
    FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=other_user,
        data_type='gtfs',
        name='Other user static feed',
    )
    RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=other_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='Other user realtime feed',
    )

    api_client.force_authenticate(user=normal_user)
    response = api_client.get('/api/data_manager/submissions/')

    assert response.status_code == 200, response.data
    assert response.data['user'] == normal_user.id
    assert [item['id'] for item in response.data['static']] == [static_submission.id]
    assert response.data['static'][0]['transport_organization'] == org.transport_organization
    assert [item['id'] for item in response.data['realtime']] == [realtime_submission.id]
    assert response.data['realtime'][0]['transport_organization'] == org.transport_organization
    assert response.data['realtime'][0]['protocol'] == RealtimeSubmission.PROTOCOL_GBFS
    assert 'endpoints' not in response.data['realtime'][0]
    assert 'history' not in response.data['realtime'][0]
    assert 'note' not in response.data['realtime'][0]
    assert 'license' not in response.data['realtime'][0]


def test_realtime_submission_static_feed_must_match_organization(normal_user, org):
    other_org = TransportOrganization.objects.create(
        region="Other Region", transport_organization="Other Org"
    )
    static_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Published static feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=static_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )

    realtime = RealtimeSubmission(
        transport_organization=other_org,
        submitted_by=normal_user,
        static_submission=static_submission,
        protocol=RealtimeSubmission.PROTOCOL_GTFS_RT,
        name='Mismatched realtime feed',
    )

    with pytest.raises(ValidationError) as exc:
        realtime.full_clean()

    assert 'static_submission' in exc.value.message_dict


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
def test_realtime_validation_advances_to_stage_3_and_caches_proxy(
    org, normal_user, settings, tmp_path
):
    from unittest.mock import MagicMock

    from data_manager.tasks import validate_realtime_submission_task

    settings.MEDIA_ROOT = tmp_path
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='GBFS verify',
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.com/gbfs.json',
        interval=60,
        hide_original=True,
        is_original=True,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.content = b'{"data":{}}'
    mock_response.raise_for_status = MagicMock()

    with (
        patch('data_manager.net_security.safe_get', return_value=mock_response),
        patch('data_manager.scheduler.safe_download', fake_download(b'{"data":{}}')),
    ):
        result = validate_realtime_submission_task(rts.id)

    assert result['status'] == 'ok'
    rts.refresh_from_db()
    assert rts.current_stage == 3
    ep = rts.endpoints.get(endpoint_type='gbfs')
    assert ep.cached_file


def test_eligible_static_submissions_for_realtime_endpoint(api_client, normal_user, org):
    gtfs_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Published GTFS feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=gtfs_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )
    netex_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='netex',
        name='Published NeTEx feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=netex_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )
    other_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='other',
        name='Published unsupported feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=other_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )

    api_client.force_authenticate(user=normal_user)
    response = api_client.get(
        f'/api/data_manager/realtime-submissions/eligible-static-submissions/{org.id}/',
    )

    assert response.status_code == 200, response.data
    by_id = {item['id']: item for item in response.data['results']}
    assert by_id[gtfs_submission.id]['allowed_realtime_protocols'] == ['gtfs_rt']
    assert by_id[netex_submission.id]['allowed_realtime_protocols'] == ['siri']
    assert other_submission.id not in by_id

    gtfs_response = api_client.get(
        f'/api/data_manager/realtime-submissions/eligible-static-submissions/{org.id}/gtfs/',
    )
    assert gtfs_response.status_code == 200, gtfs_response.data
    assert [item['id'] for item in gtfs_response.data['results']] == [gtfs_submission.id]

    netex_response = api_client.get(
        f'/api/data_manager/realtime-submissions/eligible-static-submissions/{org.id}/netex/',
    )
    assert netex_response.status_code == 200, netex_response.data
    assert [item['id'] for item in netex_response.data['results']] == [netex_submission.id]

    other_response = api_client.get(
        f'/api/data_manager/realtime-submissions/eligible-static-submissions/{org.id}/other/',
    )
    assert other_response.status_code == 200, other_response.data
    assert other_response.data['results'] == []


def test_gbfs_cannot_be_linked_to_static_submission(normal_user, org):
    static_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Published GTFS feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=static_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )

    realtime = RealtimeSubmission(
        transport_organization=org,
        submitted_by=normal_user,
        static_submission=static_submission,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
        name='Invalid GBFS attachment',
    )

    with pytest.raises(ValidationError) as exc:
        realtime.full_clean()

    assert 'static_submission' in exc.value.message_dict


def test_realtime_protocol_must_match_static_feed_type(normal_user, org):
    netex_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='netex',
        name='Published NeTEx feed',
    )
    FeedSubmissionHistory.objects.create(
        submission=netex_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )

    realtime = RealtimeSubmission(
        transport_organization=org,
        submitted_by=normal_user,
        static_submission=netex_submission,
        protocol=RealtimeSubmission.PROTOCOL_GTFS_RT,
        name='Invalid GTFS-RT attachment',
    )

    with pytest.raises(ValidationError) as exc:
        realtime.full_clean()

    assert 'static_submission' in exc.value.message_dict


# ---------------------------------------------------------------------------
# Regression: deletion policy, RT endpoint edits, resubmission re-validation,
# history-ordering tiebreak
# ---------------------------------------------------------------------------


def test_owner_cannot_delete_submission_after_upload(api_client, normal_user, admin_user, org):
    """Policy: uploaded submissions belong to the audit trail — only Admin deletes."""
    api_client.force_authenticate(user=normal_user)
    response = api_client.post(
        '/api/data_manager/feed-submissions/',
        {
            'transport_organization': str(org.id),
            'data_type': 'other',
            'name': 'To delete',
            'static_entry.url': 'https://example.org/data.bin',
            'static_entry.download_time_1': '03:00',
        },
        format='multipart',
    )
    assert response.status_code == 201, response.data
    submission_id = response.data['id']

    response = api_client.delete(f'/api/data_manager/feed-submissions/{submission_id}/')
    assert response.status_code == 403

    api_client.force_authenticate(user=admin_user)
    response = api_client.delete(f'/api/data_manager/feed-submissions/{submission_id}/')
    assert response.status_code == 204
    assert not FeedSubmission.objects.filter(pk=submission_id).exists()


def test_owner_cannot_delete_realtime_submission(api_client, normal_user, admin_user, org):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )

    api_client.force_authenticate(user=normal_user)
    response = api_client.delete(f'/api/data_manager/realtime-submissions/{rts.id}/')
    assert response.status_code == 403

    api_client.force_authenticate(user=admin_user)
    response = api_client.delete(f'/api/data_manager/realtime-submissions/{rts.id}/')
    assert response.status_code == 204


def test_admin_endpoint_edit_keeps_published_rt_stage(
    api_client, admin_role_user, normal_user, org, django_capture_on_commit_callbacks
):
    """Replacing endpoints of a published RT must not silently unpublish it."""
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=admin_role_user,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.org/gbfs.json',
        interval=30,
    )

    api_client.force_authenticate(user=admin_role_user)
    with (
        patch('data_manager.tasks.validate_realtime_submission_task.delay') as validate_mock,
        patch('data_manager.tasks.schedule_realtime_endpoint_fetches') as schedule_mock,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = api_client.patch(
            f'/api/data_manager/realtime-submissions/{rts.id}/',
            {
                'endpoints': [
                    {
                        'endpoint_type': 'gbfs',
                        'url': 'https://example.org/v2/gbfs.json',
                        'interval': 15,
                    },
                ],
            },
            format='json',
        )
    assert response.status_code == 200, response.data

    rts.refresh_from_db()
    assert rts.current_stage == 4, 'admin endpoint edit must not unpublish a live feed'
    assert (
        not rts.history.filter(
            event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
            stage_after=1,
        )
        .exclude(stage_before=0)
        .exists()
    )
    validate_mock.assert_called_once_with(rts.id)
    schedule_mock.assert_called_once_with(rts.id)


@pytest.fixture
def public_dns(monkeypatch):
    """Resolve every host to a public address without a real DNS lookup."""
    monkeypatch.setattr(
        'data_manager.net_security.socket.getaddrinfo',
        lambda host, port, *a, **k: [(2, 1, 6, '', ('93.184.216.34', port or 80))],
    )


def test_realtime_create_queues_validation_after_commit(
    api_client, normal_user, org, public_dns, django_capture_on_commit_callbacks
):
    """The worker must not read the submission before it is committed."""
    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.tasks.validate_realtime_submission_task.delay') as validate_mock:
        with django_capture_on_commit_callbacks() as callbacks:
            response = api_client.post(
                '/api/data_manager/realtime-submissions/',
                {
                    'transport_organization': org.id,
                    'protocol': 'gbfs',
                    'static_submission': None,
                    'endpoints': [
                        {'endpoint_type': 'gbfs', 'url': 'https://example.org/gbfs.json'}
                    ],
                },
                format='json',
            )
        assert response.status_code == 201, response.data
        validate_mock.assert_not_called()

        for callback in callbacks:
            callback()

    validate_mock.assert_called_once_with(response.data['id'])


def _realtime_with_secret(settings, org, owner, stage):
    """A realtime submission whose endpoint has an encrypted secret."""
    from cryptography.fernet import Fernet

    settings.FEED_AUTH_ENCRYPTION_KEY = Fernet.generate_key().decode()
    rts = _realtime_at_stage_1(org, owner)
    if stage > 1:
        RealtimeSubmissionHistory.objects.create(
            submission=rts,
            event_type=RealtimeSubmissionHistory.EVENT_COMPLETED
            if stage == 4
            else RealtimeSubmissionHistory.EVENT_STAGE_ADVANCED,
            stage_before=stage - 1,
            stage_after=stage,
        )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='gbfs',
        url='https://example.org/gbfs.json',
        hide_original=True,
        auth_type='api_key',
        auth_value='old-secret',
    )
    return rts


@pytest.mark.parametrize(('editor', 'stage'), [('normal_user', 1), ('admin_role_user', 4)])
@pytest.mark.parametrize(
    ('sent', 'expected_value'),
    [
        ({'auth_type': 'api_key'}, 'old-secret'),
        ({'auth_type': 'api_key', 'auth_value': ''}, 'old-secret'),
        ({'auth_type': 'api_key', 'auth_value': 'new-secret'}, 'new-secret'),
        ({'auth_type': 'bearer_token'}, None),
        ({'auth_type': ''}, None),
    ],
)
def test_full_edit_keeps_stored_auth_value(
    request, api_client, normal_user, org, settings, public_dns, editor, stage, sent, expected_value
):
    """The frontend sends auth_value only when the user retypes it; replacing
    the endpoints (owner at stage 1, Admin at stage 4) must not silently drop
    the stored secret."""
    rts = _realtime_with_secret(settings, org, normal_user, stage)

    api_client.force_authenticate(user=request.getfixturevalue(editor))
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'endpoints': [{'endpoint_type': 'gbfs', 'url': 'https://example.org/v2.json', **sent}]},
        format='json',
    )

    assert response.status_code == 200, response.data
    endpoint = RealtimeEndpointRT.objects.get(submission=rts)
    assert endpoint.url == 'https://example.org/v2.json'
    assert endpoint.auth_type == sent['auth_type']
    assert (endpoint.auth_value or None) == expected_value


@pytest.mark.parametrize(
    'url', ['https://other.example.net/gbfs.json', 'http://example.org/gbfs.json']
)
def test_full_edit_does_not_carry_secret_to_another_origin(
    api_client, normal_user, org, settings, public_dns, url
):
    """A stored secret is never sent to a host it was not given for: moving the
    endpoint to another origin without retyping the secret leaves it empty."""
    rts = _realtime_with_secret(settings, org, normal_user, stage=1)

    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'endpoints': [{'endpoint_type': 'gbfs', 'url': url, 'auth_type': 'api_key'}]},
        format='json',
    )

    assert response.status_code == 200, response.data
    endpoint = RealtimeEndpointRT.objects.get(submission=rts)
    assert endpoint.url == url
    assert not endpoint.auth_value


@pytest.mark.parametrize(
    ('auth_value', 'status_code', 'interval'),
    [('', 200, 120), ('new-secret', 400, 60)],
)
def test_restricted_edit_keeps_stored_auth_value(
    api_client, normal_user, org, settings, public_dns, auth_value, status_code, interval
):
    """From stage 2 the secret is locked. An empty auth_value means "not
    retyped", as on a full edit, so it keeps the secret instead of failing as
    a change; a new value is still refused."""
    rts = _realtime_with_secret(settings, org, normal_user, stage=3)

    api_client.force_authenticate(user=normal_user)
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'endpoints': [{'endpoint_type': 'gbfs', 'interval': 120, 'auth_value': auth_value}]},
        format='json',
    )

    assert response.status_code == status_code, response.data
    endpoint = RealtimeEndpointRT.objects.get(submission=rts)
    assert endpoint.interval == interval
    assert endpoint.auth_value == 'old-secret'


def test_rejected_resubmission_with_same_url_requeues_validation(
    api_client,
    normal_user,
    admin_user,
    org,
    django_capture_on_commit_callbacks,
):
    """A resubmission must restart verification even when the url is unchanged."""
    api_client.force_authenticate(user=normal_user)
    url = 'https://example.org/feed.zip'
    response = api_client.post(
        '/api/data_manager/feed-submissions/',
        {
            'transport_organization': str(org.id),
            'data_type': 'gtfs',
            'name': 'Resubmit me',
            'static_entry.url': url,
            'static_entry.download_time_1': '03:00',
        },
        format='multipart',
    )
    assert response.status_code == 201, response.data
    submission_id = response.data['id']

    api_client.force_authenticate(user=admin_user)
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission_id}/',
        {'rejection_cause': 'broken feed'},
        format='json',
    )
    assert response.status_code == 200
    submission = FeedSubmission.objects.get(pk=submission_id)
    assert submission.is_rejected

    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.tasks.validate_gtfs_feed_task.delay') as validate_mock:
        with django_capture_on_commit_callbacks(execute=True):
            response = api_client.patch(
                f'/api/data_manager/feed-submissions/{submission_id}/',
                {'static_entry': {'url': url}},
                format='json',
            )
    assert response.status_code == 200, response.data

    submission.refresh_from_db()
    assert not submission.is_rejected
    assert submission.current_stage == 2
    validate_mock.assert_called_once_with(submission.static_entry.id)


def test_latest_history_tie_resolves_by_id(normal_user, org):
    """Two rows sharing created_at must resolve to the later (higher-id) one."""
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Tie',
    )
    first = FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=1,
        stage_after=2,
        actor=normal_user,
    )
    second = FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_STAGE_ADVANCED,
        stage_before=2,
        stage_after=3,
        actor=normal_user,
    )
    # Force an exact created_at tie (auto_now_add microseconds normally differ).
    FeedSubmissionHistory.objects.filter(pk__in=[first.pk, second.pk]).update(
        created_at=first.created_at
    )

    submission = FeedSubmission.objects.get(pk=submission.pk)
    assert submission.current_stage == 3


def test_healthy_gtfs_rt_submission_advances_to_stage_3(
    monkeypatch,
    normal_user,
    org,
    settings,
    tmp_path,
):
    """A GTFS-RT submission whose endpoints answer with a valid protobuf feed
    reaches stage 3.

    History: this used to assert that a BROKEN gtfs-realtime-validator did not
    auto-reject the submission. That validator integration is gone — it only
    ever registered feeds and never read a result back, so it could not report
    anything, while its JVM held ~3.9 GB. What survives is the part that always
    did the work: the per-endpoint link check, now with the body actually
    parsed as GTFS-RT protobuf.
    """
    from data_manager.tasks import validate_realtime_submission_task

    settings.MEDIA_ROOT = tmp_path
    static_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Static for RT',
    )
    FeedSubmissionHistory.objects.create(
        submission=static_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=static_submission,
        url='https://example.org/gtfs.zip',
        download_time_1=time(3, 0),
    )
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GTFS_RT,
        static_submission=static_submission,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='trip_update',
        url='https://example.org/rt/feed',
        interval=30,
    )

    class _LinkOk:
        status_code = 200
        content = gtfs_rt_feed_bytes()

    monkeypatch.setattr(
        'data_manager.tasks.validate_realtime_submission_task.delay', lambda *a, **k: None
    )
    monkeypatch.setattr(
        'data_manager.net_security.socket.getaddrinfo',
        lambda host, port, *a, **k: [(2, 1, 6, '', ('93.184.216.34', port or 80))],
    )
    with patch('data_manager.net_security.safe_get', return_value=_LinkOk()):
        result = validate_realtime_submission_task(rts.id)

    rts.refresh_from_db()
    assert result['status'] == 'ok', result
    assert not rts.is_rejected, rts.rejection_cause
    assert rts.current_stage == 3


def test_gtfs_rt_submission_serving_garbage_is_rejected(
    monkeypatch,
    normal_user,
    org,
    settings,
    tmp_path,
):
    """An endpoint that answers 200 with non-protobuf bytes must not be published.

    Before protobuf parsing, anything not starting with '<' passed the check and
    landed in the public cache.
    """
    from data_manager.tasks import validate_realtime_submission_task

    settings.MEDIA_ROOT = tmp_path
    static_submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        data_type='gtfs',
        name='Static for RT',
    )
    FeedSubmissionHistory.objects.create(
        submission=static_submission,
        event_type=FeedSubmissionHistory.EVENT_COMPLETED,
        stage_before=3,
        stage_after=4,
        actor=normal_user,
    )
    StaticFeedEntry.objects.create(
        submission=static_submission,
        url='https://example.org/gtfs.zip',
        download_time_1=time(3, 0),
    )
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=normal_user,
        protocol=RealtimeSubmission.PROTOCOL_GTFS_RT,
        static_submission=static_submission,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=normal_user,
    )
    RealtimeEndpointRT.objects.create(
        submission=rts,
        endpoint_type='trip_update',
        url='https://example.org/rt/feed',
        interval=30,
    )

    class _Garbage:
        status_code = 200
        content = b'\x00\x01\x02 definitely not a feed'

    monkeypatch.setattr(
        'data_manager.net_security.socket.getaddrinfo',
        lambda host, port, *a, **k: [(2, 1, 6, '', ('93.184.216.34', port or 80))],
    )
    with patch('data_manager.net_security.safe_get', return_value=_Garbage()):
        result = validate_realtime_submission_task(rts.id)

    rts.refresh_from_db()
    assert result['status'] == 'rejected', result
    assert rts.is_rejected


def test_static_url_with_public_credentials_is_accepted_and_stays_public(
    api_client,
    normal_user,
    org,
    django_capture_on_commit_callbacks,
):
    """Product decision: user:pass@ URLs are allowed and treated as
    intentionally-public credentials — no forced proxying, URL shown as-is.
    Secret credentials still go through auth_type/auth_value (which proxies)."""
    api_client.force_authenticate(user=normal_user)
    url_with_creds = 'https://kd_sample:Hm5mEuPC%3F1h7@example.org/gtfs/google_transit.zip'

    with patch('data_manager.tasks.validate_gtfs_feed_task.delay') as validate_mock:
        with django_capture_on_commit_callbacks(execute=True):
            response = api_client.post(
                '/api/data_manager/feed-submissions/',
                {
                    'transport_organization': org.id,
                    'data_type': 'gtfs',
                    'name': 'Public-credentials feed',
                    'static_entry': {
                        'url': url_with_creds,
                        'download_time_1': '03:00:00',
                    },
                },
                format='json',
            )
    assert response.status_code == 201, response.data

    entry = StaticFeedEntry.objects.get(submission_id=response.data['id'])
    assert entry.url == url_with_creds  # stored verbatim
    assert entry.hide_original is False  # NOT forced into proxy mode
    assert entry.auth_type == ''
    validate_mock.assert_called_once_with(entry.id)  # validation still queued


def test_empty_auth_type_means_no_auth_and_stays_public(
    api_client, normal_user, org, django_capture_on_commit_callbacks
):
    """An empty auth_type means no authorization, so it must not force proxying."""
    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.tasks.validate_gtfs_feed_task.delay'):
        with django_capture_on_commit_callbacks(execute=True):
            response = api_client.post(
                '/api/data_manager/feed-submissions/',
                {
                    'transport_organization': org.id,
                    'data_type': 'gtfs',
                    'name': 'No-auth feed',
                    'static_entry': {
                        'url': 'https://example.org/gtfs.zip',
                        'download_time_1': '03:00:00',
                        'auth_type': '',
                    },
                },
                format='json',
            )
    assert response.status_code == 201, response.data

    entry = StaticFeedEntry.objects.get(submission_id=response.data['id'])
    assert entry.auth_type == ''
    assert entry.hide_original is False


def test_empty_auth_type_on_update_keeps_entry_public(
    api_client, normal_user, admin_user, org, django_capture_on_commit_callbacks
):
    """The update path saves with update_fields, so it needs its own check."""
    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.tasks.validate_gtfs_feed_task.delay'):
        response = api_client.post(
            '/api/data_manager/feed-submissions/',
            {
                'transport_organization': org.id,
                'data_type': 'gtfs',
                'name': 'No-auth feed',
                'static_entry': {
                    'url': 'https://example.org/gtfs.zip',
                    'download_time_1': '03:00:00',
                },
            },
            format='json',
        )
    assert response.status_code == 201, response.data
    submission_id = response.data['id']
    # A rejection reopens the source for the owner.
    api_client.force_authenticate(user=admin_user)
    api_client.patch(
        f'/api/data_manager/feed-submissions/{submission_id}/',
        {'rejection_cause': 'fix the source'},
        format='json',
    )

    api_client.force_authenticate(user=normal_user)
    with patch('data_manager.tasks.validate_gtfs_feed_task.delay'):
        with django_capture_on_commit_callbacks(execute=True):
            response = api_client.patch(
                f'/api/data_manager/feed-submissions/{submission_id}/',
                {'static_entry': {'url': 'https://example.org/gtfs.zip', 'auth_type': ''}},
                format='json',
            )
    assert response.status_code == 200, response.data

    entry = StaticFeedEntry.objects.get(submission_id=submission_id)
    assert entry.auth_type == ''
    assert entry.hide_original is False


def test_null_string_fields_are_rejected(api_client, normal_user, org):
    """String fields have one empty value, ''; null is a 400, not a second one."""
    api_client.force_authenticate(user=normal_user)
    response = api_client.post(
        '/api/data_manager/feed-submissions/',
        {
            'transport_organization': org.id,
            'data_type': 'gtfs',
            'name': 'Feed',
            'note': None,
            'static_entry': {
                'url': 'https://example.org/gtfs.zip',
                'download_time_1': '03:00:00',
                'license': None,
            },
        },
        format='json',
    )
    assert response.status_code == 400
    assert response.data['note'][0].code == 'null'
    assert response.data['static_entry']['license'][0].code == 'null'


def test_upload_succeeds_when_broker_is_down(
    api_client, normal_user, org, django_capture_on_commit_callbacks
):
    """A broker outage must not turn a successful upload into HTTP 500.

    The post_save signal queues GTFS validation on commit; when Redis is
    unreachable .delay() raises, and that used to bubble up as a 500 after
    the submission had already been written."""
    api_client.force_authenticate(user=normal_user)
    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')

    def broker_down(*args, **kwargs):
        raise OSError('Error 111 connecting to redis:6379. Connection refused.')

    with patch(
        'data_manager.tasks.validate_gtfs_feed_task.delay', side_effect=broker_down
    ) as delay_mock:
        with django_capture_on_commit_callbacks(execute=True), open(gtfs_path, 'rb') as fh:
            response = api_client.post(
                '/api/data_manager/feed-submissions/',
                {
                    'transport_organization': str(org.id),
                    'data_type': 'gtfs',
                    'name': 'Upload with broker down',
                    'static_entry.file': fh,
                },
                format='multipart',
            )

    assert response.status_code == 201, response.data
    delay_mock.assert_called_once()
    submission = FeedSubmission.objects.get(pk=response.data['id'])
    assert submission.static_entry.file  # file stored despite the outage
    assert submission.current_stage == 2


@pytest.mark.django_db(transaction=True)
def test_gtfs_validation_is_queued_after_the_upload_commits(api_client, normal_user, org):
    """The worker must find the submission at stage 2. Queued earlier (inside
    the serializer's transaction, before the uploaded history row), it could
    see an uncommitted row or a stage-1 submission and advance it to stage 3
    before the uploaded row (stage 2) landed on top."""
    stages_when_queued = []

    def record_stage(entry_id):
        submission = StaticFeedEntry.objects.get(pk=entry_id).submission
        stages_when_queued.append(submission.current_stage)

    api_client.force_authenticate(user=normal_user)
    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')
    with patch('data_manager.tasks.validate_gtfs_feed_task.delay', side_effect=record_stage):
        with open(gtfs_path, 'rb') as fh:
            response = api_client.post(
                '/api/data_manager/feed-submissions/',
                {
                    'transport_organization': str(org.id),
                    'data_type': 'gtfs',
                    'name': 'Queued after commit',
                    'static_entry.file': fh,
                },
                format='multipart',
            )

    assert response.status_code == 201, response.data
    assert stages_when_queued == [2]


def test_file_upload_with_download_time_returns_400_not_500(api_client, normal_user, org):
    """Regression (production 500): uploading a ZIP together with
    download_time_1 (which only applies to URL sources) hit the model's
    clean(), whose Django ValidationError escaped DRF as HTTP 500."""
    api_client.force_authenticate(user=normal_user)
    gtfs_path = os.path.join(os.path.dirname(__file__), 'GTFS_correct.zip')
    before = FeedSubmission.objects.count()

    with open(gtfs_path, 'rb') as fh:
        response = api_client.post(
            '/api/data_manager/feed-submissions/',
            {
                'transport_organization': str(org.id),
                'data_type': 'gtfs',
                'name': 'File plus download time',
                'static_entry.file': fh,
                'static_entry.download_time_1': '03:00:00',
            },
            format='multipart',
        )

    assert response.status_code == 400, response.status_code
    assert 'download_time_1' in str(response.data), response.data
    # Atomic create: the rejected entry must not leave an orphan submission.
    assert FeedSubmission.objects.count() == before


def test_url_without_download_time_returns_400_not_500(api_client, normal_user, org):
    """Mirror case: a URL source REQUIRES download_time_1."""
    api_client.force_authenticate(user=normal_user)
    before = FeedSubmission.objects.count()

    response = api_client.post(
        '/api/data_manager/feed-submissions/',
        {
            'transport_organization': org.id,
            'data_type': 'gtfs',
            'name': 'URL without schedule',
            'static_entry': {'url': 'https://example.org/gtfs.zip'},
        },
        format='json',
    )

    assert response.status_code == 400, response.status_code
    assert 'download_time_1' in str(response.data), response.data
    assert FeedSubmission.objects.count() == before


def _feed_at_stage_2(org, user):
    submission = FeedSubmission.objects.create(
        transport_organization=org,
        submitted_by=user,
        data_type='gtfs',
        name='Awaiting review',
    )
    FeedSubmissionHistory.objects.create(
        submission=submission,
        event_type=FeedSubmissionHistory.EVENT_UPLOADED,
        stage_before=1,
        stage_after=2,
        actor=user,
    )
    return submission


def _realtime_at_stage_1(org, user):
    rts = RealtimeSubmission.objects.create(
        transport_organization=org,
        submitted_by=user,
        protocol=RealtimeSubmission.PROTOCOL_GBFS,
    )
    RealtimeSubmissionHistory.objects.create(
        submission=rts,
        event_type=RealtimeSubmissionHistory.EVENT_UPLOADED,
        stage_before=0,
        stage_after=1,
        actor=user,
    )
    return rts


@pytest.mark.parametrize('reviewer', ['admin_role_user', 'helper_user'])
def test_feed_reject_patch_response_reflects_rejection(
    request, api_client, reviewer, normal_user, org
):
    submission = _feed_at_stage_2(org, normal_user)
    api_client.force_authenticate(user=request.getfixturevalue(reviewer))
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'rejection_cause': 'Missing stops.txt'},
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['is_rejected'] is True
    assert response.data['rejection_cause'] == 'Missing stops.txt'
    assert response.data['rejection_reasons'] is None
    assert response.data['current_stage'] == 1


@pytest.mark.parametrize('reviewer', ['admin_role_user', 'helper_user'])
def test_feed_stage_patch_response_reflects_new_stage(
    request, api_client, reviewer, normal_user, org
):
    submission = _feed_at_stage_2(org, normal_user)
    api_client.force_authenticate(user=request.getfixturevalue(reviewer))
    response = api_client.patch(
        f'/api/data_manager/feed-submissions/{submission.id}/',
        {'stage': 3},
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['current_stage'] == 3
    assert response.data['is_rejected'] is False


@pytest.mark.parametrize('reviewer', ['admin_role_user', 'helper_user'])
def test_realtime_reject_patch_response_reflects_rejection(
    request, api_client, reviewer, normal_user, org
):
    rts = _realtime_at_stage_1(org, normal_user)
    api_client.force_authenticate(user=request.getfixturevalue(reviewer))
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'rejection_cause': 'Feed unreachable'},
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['is_rejected'] is True
    assert response.data['rejection_cause'] == 'Feed unreachable'
    assert response.data['current_stage'] == 1


@pytest.mark.parametrize('reviewer', ['admin_role_user', 'helper_user'])
def test_realtime_stage_patch_response_reflects_new_stage(
    request, api_client, reviewer, normal_user, org
):
    rts = _realtime_at_stage_1(org, normal_user)
    api_client.force_authenticate(user=request.getfixturevalue(reviewer))
    response = api_client.patch(
        f'/api/data_manager/realtime-submissions/{rts.id}/',
        {'stage': 3},
        format='json',
    )
    assert response.status_code == 200, response.data
    assert response.data['current_stage'] == 3
    assert response.data['is_rejected'] is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('error_count', 'event_type', 'stage_after'),
    [
        (0, FeedSubmissionHistory.EVENT_STAGE_ADVANCED, 3),
        (3, FeedSubmissionHistory.EVENT_REJECTED, 1),
    ],
)
def test_overlapping_gtfs_validations_record_the_stage_change_once(
    normal_user, org, settings, error_count, event_type, stage_after
):
    """Two runs for one entry (upload signal, proxy refresh, manage.py
    retry_gtfs_validation) both read stage 2 and both appended the
    transition, leaving two 2 -> 3 (or 2 -> 1) rows in the audit trail."""
    settings.HOST_MEDIA_ROOT = str(settings.MEDIA_ROOT)
    submission = _feed_at_stage_2(org, normal_user)
    entry = StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'PK\x03\x04data', name='feed.zip'),
    )

    real_current_stage = FeedSubmission.current_stage
    both_read = threading.Barrier(2)

    def current_stage_then_wait(submission):
        stage = real_current_stage.fget(submission)
        # Hold each run between reading the stage and writing the history row
        # until the other run has read it too. When the runs are serialized
        # the other one never gets here, so the wait times out and both go on.
        with contextlib.suppress(threading.BrokenBarrierError):
            both_read.wait(timeout=1)
        return stage

    def run_validation():
        try:
            validate_gtfs_feed_task(entry.id)
        finally:
            connection.close()

    with (
        patch('docker.from_env', _mock_docker_from_env(error_count)),
        patch.object(FeedSubmission, 'current_stage', property(current_stage_then_wait)),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        runs = [pool.submit(run_validation) for _ in range(2)]
        for run in runs:
            run.result()

    transitions = FeedSubmissionHistory.objects.filter(
        submission=submission, event_type=event_type
    ).values_list('stage_before', 'stage_after')
    assert list(transitions) == [(2, stage_after)]


def test_automatic_rejection_is_shown_as_rejection_reasons(api_client, normal_user, org, settings):
    settings.HOST_MEDIA_ROOT = str(settings.MEDIA_ROOT)
    submission = _feed_at_stage_2(org, normal_user)
    entry = StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'PK\x03\x04data', name='feed.zip'),
    )
    with patch('docker.from_env', _mock_docker_from_env(3)):
        validate_gtfs_feed_task(entry.id)
    api_client.force_authenticate(user=normal_user)

    detail = api_client.get(f'/api/data_manager/feed-submissions/{submission.id}/').data
    listed = api_client.get('/api/data_manager/submissions/').data['static']

    assert detail['rejection_cause'] is None
    assert detail['rejection_reasons'] == [_feed_invalid(3)]
    assert detail['history'][0]['reasons'] == [_feed_invalid(3)]
    assert [row['has_rejection_cause'] for row in listed] == [True]


def test_failed_revalidation_of_rejected_feed_records_only_a_new_cause(normal_user, org, settings):
    """A rejected submission can be re-validated without leaving stage 1 (e.g.
    an Admin replaced its file). A new failure is recorded with its own cause;
    the same failure again is not recorded twice."""
    settings.HOST_MEDIA_ROOT = str(settings.MEDIA_ROOT)
    submission = _feed_at_stage_2(org, normal_user)
    entry = StaticFeedEntry.objects.create(
        submission=submission,
        file=ContentFile(b'PK\x03\x04data', name='feed.zip'),
    )

    for error_count in (3, 3, 5):
        with patch('docker.from_env', _mock_docker_from_env(error_count)):
            validate_gtfs_feed_task(entry.id)

    rejections = (
        submission.history.filter(event_type=FeedSubmissionHistory.EVENT_REJECTED)
        .order_by('created_at', 'id')
        .values_list('stage_before', 'reasons')
    )
    assert list(rejections) == [
        (2, [_feed_invalid(3)]),
        (1, [_feed_invalid(5)]),
    ]


def _feed_invalid(error_count):
    return rr.rejection_reason(
        rr.GTFS_FEED_INVALID,
        error_count=error_count,
        notices={'test_validation_error': error_count},
    )
