"""Tests for moving signature images out of the public S3 prefix"""

import json
import threading
import time
from contextlib import nullcontext
from io import StringIO

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from wagtail.images import get_image_model
from wagtail.images.forms import get_image_form
from wagtail.images.tests.utils import get_test_image_file
from wagtail_factories import ImageFactory

from cms.factories import (
    CertificatePageFactory,
    CoursePageFactory,
    ProgramPageFactory,
    SignatoryPageFactory,
)
from cms.signature_images import SignatureImageMoveError, move_signature_image
from courses.models import VerifiableCredential

pytestmark = [
    pytest.mark.django_db,
    # Wagtail never closes the temporary file it renders into.
    pytest.mark.filterwarnings(
        "ignore:Exception ignored in. <function SpooledTemporaryFile.__del__"
        ":pytest.PytestUnraisableExceptionWarning",
        "ignore:Unclosed file <tempfile.SpooledTemporaryFile:ResourceWarning",
    ),
]


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    """Write files to a temporary directory."""
    settings.MEDIA_ROOT = str(tmp_path)


def _file_name(image):
    """Return the image's stored path"""
    return get_image_model().objects.get(pk=image.pk).file.name


def _signature_files():
    """Return every file stored under signatures/"""
    return [
        name
        for folder in default_storage.listdir("signatures")[0]
        for name in default_storage.listdir(f"signatures/{folder}")[1]
    ]


def _run(*args):
    """Run the command and return its output"""
    out = StringIO()
    call_command("move_signature_images", *args, stdout=out, stderr=out)
    return out.getvalue()


def _assert_moved(image, old_name):
    """Assert the image is readable under signatures/ and its old file is gone"""
    new_name = _file_name(image)
    assert new_name.startswith("signatures/")
    assert default_storage.exists(new_name)
    assert not default_storage.exists(old_name)


def test_saving_signatory_moves_image(django_capture_on_commit_callbacks):
    """A new signatory's image should move, and its certificate should use the new URL"""
    image = ImageFactory.create()
    old_name = image.file.name
    assert old_name.startswith("original_images/")

    with django_capture_on_commit_callbacks(execute=True):
        signatory = SignatoryPageFactory.create(signature_image=image)

    _assert_moved(image, old_name)
    # Saving the in-memory instance must not bring the old path back
    image.save()
    assert _file_name(image).startswith("signatures/")

    certificate_page = CertificatePageFactory.create(
        parent=CoursePageFactory.create(certificate_page=None),
        signatories__0__signatory__page=signatory,
    )
    assert certificate_page.signatory_items[0]["signature_image"] == (
        f"/media/{_file_name(image)}"
    )


def test_stale_instance_does_not_move_again(django_capture_on_commit_callbacks):
    """A signatory holding the image as it was before a move should save cleanly"""
    image = ImageFactory.create()
    stale_image = get_image_model().objects.get(pk=image.pk)
    with django_capture_on_commit_callbacks(execute=True):
        signatory = SignatoryPageFactory.create(signature_image=image)
    moved_name = _file_name(image)

    signatory.signature_image = stale_image
    with django_capture_on_commit_callbacks() as callbacks:
        signatory.save()
    # Run outside the capture: a robust callback would only log a failure.
    for callback in callbacks:
        callback()

    assert _file_name(image) == moved_name
    assert stale_image.file.name == moved_name
    assert _signature_files() == [moved_name.rsplit("/", 1)[-1]]


def test_draft_signature_moves_image(django_capture_on_commit_callbacks):
    """An image that only a draft uses should move too"""
    signatory = SignatoryPageFactory.create()
    image = ImageFactory.create()
    old_name = image.file.name

    signatory.signature_image = image
    with django_capture_on_commit_callbacks(execute=True):
        signatory.save_revision()

    _assert_moved(image, old_name)


def test_replacing_signature_file_moves_it(django_capture_on_commit_callbacks):
    """A new file uploaded to an existing signature image should move"""
    with django_capture_on_commit_callbacks(execute=True):
        image = SignatoryPageFactory.create().signature_image
    first_name = _file_name(image)
    image = get_image_model().objects.get(pk=image.pk)

    form = get_image_form(get_image_model())(
        {"title": "New", "collection": image.collection_id},
        {
            "file": SimpleUploadedFile(
                "new.png", get_test_image_file(size=(300, 100)).file.getvalue()
            )
        },
        instance=image,
    )
    assert form.is_valid(), form.errors
    with django_capture_on_commit_callbacks(execute=True):
        form.save()

    _assert_moved(image, "original_images/new.png")
    assert _file_name(image).endswith("/new.png")
    assert not default_storage.exists(first_name)


def test_other_images_stay_put(django_capture_on_commit_callbacks):
    """Saving an image no signatory uses should leave it alone"""
    image = ImageFactory.create()
    with django_capture_on_commit_callbacks(execute=True):
        image.save()
    assert _file_name(image).startswith("original_images/")


def test_storage_failure_does_not_fail_save(mocker, django_capture_on_commit_callbacks):
    """A failed move should leave the signatory saved and the image where it was"""
    mocker.patch(
        "cms.signature_images.move_signature_image", side_effect=OSError("S3 is down")
    )
    with django_capture_on_commit_callbacks(execute=True):
        signatory = SignatoryPageFactory.create()
    assert _file_name(signatory.signature_image).startswith("original_images/")


def test_command_moves_images(django_capture_on_commit_callbacks):
    """The command should move the file and clear renditions, and be safe to rerun"""
    image = SignatoryPageFactory.create().signature_image
    old_name = image.file.name
    rendition_name = image.get_rendition("max-150x50").file.name

    assert "Would move 1" in _run()
    assert _file_name(image) == old_name

    # Wagtail deletes the rendition files on commit
    with django_capture_on_commit_callbacks(execute=True):
        assert "Moved 1, skipped 0, failed 0" in _run("--commit")
    _assert_moved(image, old_name)
    assert not image.renditions.exists()
    assert not default_storage.exists(rendition_name)

    moved = get_image_model().objects.get(pk=image.pk)
    assert default_storage.exists(moved.get_rendition("max-150x50").file.name)
    assert "Moved 0" in _run("--commit")


def test_command_moves_replaced_signatures():
    """Images only an old revision of a signatory uses should move"""
    signatory = SignatoryPageFactory.create()
    old_image = signatory.signature_image
    old_name = old_image.file.name
    signatory.save_revision().publish()
    signatory.signature_image = ImageFactory.create()
    signatory.save_revision().publish()

    assert "Moved 2" in _run("--commit")
    _assert_moved(old_image, old_name)


@pytest.mark.parametrize("page_factory", [CoursePageFactory, ProgramPageFactory])
@pytest.mark.parametrize("still_used", [True, False])
def test_feature_images_are_skipped(
    page_factory, still_used, django_capture_on_commit_callbacks
):
    """An image that is or was a feature image should be reported and left in place"""
    image = ImageFactory.create()
    page = page_factory.create(feature_image=image)
    if not still_used:
        page.save_revision()
        page.feature_image = None
        page.save()
    with django_capture_on_commit_callbacks(execute=True):
        SignatoryPageFactory.create(signature_image=image)
    old_name = image.file.name

    output = _run("--commit")

    assert f"{old_name} skipped, also a feature image" in output
    assert "Moved 0, skipped 1" in output
    assert _file_name(image) == old_name
    assert default_storage.exists(old_name)


def test_credential_images_are_skipped():
    """An image an issued credential links to should stay, even with no revision left"""
    image = SignatoryPageFactory.create().signature_image
    VerifiableCredential.objects.create(
        credential_data={
            "credentialSubject": {
                "achievement": {
                    "image": {"id": f"https://bucket.example.com/{image.file.name}"}
                }
            }
        }
    )
    assert "Moved 0, skipped 1" in _run("--commit")
    assert default_storage.exists(image.file.name)


@pytest.mark.parametrize(
    "achievement",
    [
        {},
        {"image": None},
        {"image": "https://bucket.example.com/{name}"},
        {"image": {"id": "https://bucket.example.com/{name}.png"}},
        {"image": {"id": "https://bucket.example.com/other/x{name}"}},
    ],
)
def test_unrelated_credentials_do_not_block_a_move(achievement):
    """Credentials with no image, another shape, or a similar path should not match"""
    image = SignatoryPageFactory.create().signature_image
    achievement = json.loads(json.dumps(achievement).replace("{name}", image.file.name))
    VerifiableCredential.objects.create(
        credential_data={"credentialSubject": {"achievement": achievement}}
    )
    assert "Moved 1, skipped 0" in _run("--commit")


def test_stale_save_keeps_moved_path():
    """An edit that loaded the image before the move should not restore the old path"""
    image = SignatoryPageFactory.create().signature_image
    stale = get_image_model().objects.get(pk=image.pk)
    move_signature_image(image)

    stale.title = "New title"
    with CaptureQueriesContext(connection) as queries:
        stale.save()
    # The lock is what makes this hold when the move hasn't committed yet
    assert any("FOR UPDATE" in query["sql"] for query in queries)

    saved = get_image_model().objects.get(pk=image.pk)
    assert saved.title == "New title"
    assert saved.file.name == image.file.name


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("in_transaction", [True, False])
def test_edit_during_an_uncommitted_move_keeps_moved_path(mocker, in_transaction):
    """An edit saved between a move's update and its commit should wait for the move"""
    image = ImageFactory.create()
    stale = get_image_model().objects.get(pk=image.pk)
    updated, may_commit = threading.Event(), threading.Event()
    errors = []

    def pause_before_commit():
        updated.set()
        may_commit.wait(10)

    # Clearing renditions is the last step before the move commits
    renditions = mocker.patch.object(get_image_model(), "renditions")
    renditions.all.return_value.delete.side_effect = pause_before_commit

    def run(func):
        try:
            func()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    def edit():
        stale.title = "Edited"
        with transaction.atomic() if in_transaction else nullcontext():
            stale.save()

    def edit_is_waiting():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            return cursor.fetchone()[0] > 0

    move_thread = threading.Thread(
        target=run, args=(lambda: move_signature_image(image),)
    )
    edit_thread = threading.Thread(target=run, args=(edit,))
    move_thread.start()
    assert updated.wait(10)
    edit_thread.start()
    deadline = time.monotonic() + 10
    while not (waiting := edit_is_waiting()) and time.monotonic() < deadline:
        time.sleep(0.05)
    may_commit.set()
    move_thread.join(10)
    edit_thread.join(10)

    assert errors == []
    assert waiting
    saved = get_image_model().objects.get(pk=image.pk)
    assert saved.title == "Edited"
    assert saved.file.name.startswith("signatures/")
    assert default_storage.exists(saved.file.name)


def test_losing_a_concurrent_move_keeps_the_winners_file(mocker):
    """Two moves of one image should never share a file, even if S3 says a name is free"""
    image = SignatoryPageFactory.create().signature_image
    stale = get_image_model().objects.get(pk=image.pk)
    # S3 overwrites an existing key when the name check ran before the other upload
    storage = image.file.storage
    names = []

    def save(name, content, max_length=None):
        names.append(name)
        return real_save(name, content)

    real_save = storage.save
    mocker.patch.object(storage, "save", side_effect=save)
    content = image.file.read()
    move_signature_image(image)
    # The losing move read the file before the winner deleted it
    real_save(stale.file.name, SimpleUploadedFile("old", content))
    with pytest.raises(SignatureImageMoveError, match="was replaced"):
        move_signature_image(stale)

    assert len(set(names)) == 2
    assert default_storage.exists(_file_name(image))


def test_command_continues_after_failure():
    """A missing file should be reported without stopping the other moves"""
    broken, good = (
        page.signature_image for page in SignatoryPageFactory.create_batch(2)
    )
    broken_name, good_name = broken.file.name, good.file.name
    default_storage.delete(broken_name)

    with pytest.raises(CommandError, match="1 signature image"):
        _run("--commit")

    assert _file_name(broken) == broken_name
    _assert_moved(good, good_name)


def test_bad_copy_keeps_original(mocker):
    """If the copy doesn't match, the original should stay and the copy should go"""
    image = SignatoryPageFactory.create().signature_image
    old_name = image.file.name

    def save_corrupted(name, content, max_length=None):
        return real_save(name, SimpleUploadedFile("bad", b"truncated"))

    real_save = default_storage.save
    mocker.patch.object(image.file.storage, "save", side_effect=save_corrupted)

    with pytest.raises(SignatureImageMoveError, match="does not match"):
        move_signature_image(image)

    assert _file_name(image) == old_name
    assert default_storage.exists(old_name)
    assert _signature_files() == []


def test_concurrent_replacement_wins():
    """If the image's file changed meanwhile, the move should back out"""
    image = SignatoryPageFactory.create().signature_image
    old_name = image.file.name
    get_image_model().objects.filter(pk=image.pk).update(file="original_images/x.png")

    with pytest.raises(SignatureImageMoveError, match="was replaced"):
        move_signature_image(image)

    assert _file_name(image) == "original_images/x.png"
    assert default_storage.exists(old_name)
    assert _signature_files() == []
