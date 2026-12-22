import pytest

from courses.constants import PROGRAM_ENROLLMENT_MODES
from courses.factories import ProgramCertificateFactory, ProgramEnrollmentFactory
from courses.serializers.v3.programs import ProgramEnrollmentSerializer
from main.test_utils import assert_drf_json_equal

pytestmark = [pytest.mark.django_db]


@pytest.mark.parametrize("enrollment_mode", PROGRAM_ENROLLMENT_MODES)
@pytest.mark.parametrize("with_certificate", [True, False])
def test_serialize_program_enrollment(user, with_certificate, enrollment_mode):
    """Test Program serialization"""
    enrollment = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=enrollment_mode
    )
    certificate = (
        ProgramCertificateFactory.create(program=enrollment.program, user=user)
        if with_certificate
        else None
    )

    data = ProgramEnrollmentSerializer(instance=enrollment).data

    assert_drf_json_equal(
        data,
        {
            "program": {
                "display_mode": None,
                "id": enrollment.program.id,
                "readable_id": enrollment.program.readable_id,
                "title": enrollment.program.title,
                "program_type": enrollment.program.program_type,
                "live": enrollment.program.live,
                "has_live_product_page": enrollment.program.has_live_product_page,
            },
            "certificate": {
                "uuid": certificate.uuid,
                "link": certificate.link,
                "issue_date": certificate.issue_date,
            }
            if with_certificate
            else None,
            "enrollment_mode": enrollment_mode,
            "track": None,
        },
    )
