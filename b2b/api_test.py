"""Tests for B2B API functions."""

import logging
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import faker
import freezegun
import pytest
import reversion
from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from mitol.common.utils import now_in_utc
from opaque_keys.edx.keys import CourseKey
from requests import ConnectionError as RequestsConnectionError
from requests import HTTPError, Response

from b2b import factories
from b2b.api import (
    _apply_available_discount,
    _determine_contract_for_user_product,
    _enroll_in_program_for_b2b,
    _get_or_create_contract_discount,
    _get_source_runs_for_course,
    _handle_extra_enrollment_codes,
    _validate_b2b_enrollment_prerequisites,
    add_user_org_membership,
    apply_contract_discounts_to_basket,
    create_b2b_enrollment,
    create_contract_run,
    create_contract_run_key,
    ensure_contract_run_pricing,
    ensure_contract_run_products,
    ensure_enrollment_codes_exist,
    find_unlinked_page_for_alias,
    get_active_contracts_from_basket_items,
    get_contract_products_with_bad_pricing,
    get_contract_runs_without_products,
    get_user_b2b_organizations,
    import_and_create_contract_run,
    move_run_to_retirement_contract,
    process_add_org_membership,
    process_remove_org_membership,
    reconcile_keycloak_orgs,
    reconcile_single_keycloak_org,
    reconcile_user_orgs,
    upgrade_user_enrollments_for_contracts,
    validate_basket_for_b2b_purchase,
)
from b2b.constants import (
    B2B_RUN_TAG_FORMAT,
    CONTRACT_MEMBERSHIP_CODE,
    CONTRACT_MEMBERSHIP_MANAGED,
    ONBOARDING_STATE_ORG_CREATED,
)
from b2b.exceptions import (
    KeycloakAdminImproperlyConfiguredError,
    SourceCourseIncompleteError,
)
from b2b.factories import ContractPageFactory, OrganizationPageFactory
from b2b.keycloak_admin_api import MEMBERSHIP_CREDENTIALS
from b2b.models import (
    ContractPage,
    ContractProgramItem,
    DiscountContractAttachmentRedemption,
    OrganizationIndexPage,
    OrganizationPage,
    UserOrganization,
)
from courses.constants import (
    ENROLL_CHANGE_STATUS_DEFERRED,
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.factories import (
    CourseFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    DepartmentFactory,
    EnrollmentModeFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.models import CourseRunEnrollment, ProgramEnrollment
from ecommerce.api import apply_discount_to_basket
from ecommerce.api_test import create_basket
from ecommerce.constants import (
    DISCOUNT_TYPE_FIXED_PRICE,
    REDEMPTION_TYPE_ONE_TIME,
    REDEMPTION_TYPE_UNLIMITED,
    DiscountApplication,
)
from ecommerce.factories import (
    BasketFactory,
    BasketItemFactory,
    OneTimeDiscountFactory,
    OrderFactory,
    ProductFactory,
    UnlimitedUseDiscountFactory,
)
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    Discount,
    DiscountProduct,
    DiscountRedemption,
    Line,
    OrderStatus,
    UserDiscount,
)
from main.constants import (
    B2B_USER_LATEST_SESSION_CACHE,
    B2B_USER_ORG_MEMBERSHIP_CACHE,
    USER_MSG_TYPE_B2B_DISALLOWED,
    USER_MSG_TYPE_B2B_ENROLL_SUCCESS,
    USER_MSG_TYPE_B2B_ERROR_ALREADY_ENROLLED,
    USER_MSG_TYPE_B2B_ERROR_AMBIGUOUS_CONTRACT,
    USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT,
    USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH,
    USER_MSG_TYPE_B2B_ERROR_NOT_ENROLLABLE,
    USER_MSG_TYPE_B2B_ERROR_REQUIRES_CHECKOUT,
)
from main.utils import date_to_datetime
from openedx.constants import (
    COURSE_RUN_CLONE_STATUS_PENDING,
    EDX_ENROLLMENT_AUDIT_MODE,
    EDX_ENROLLMENT_VERIFIED_MODE,
)
from openedx.models import CourseRunClone
from users.factories import UserFactory
from variants.models import SupportedVariant

FAKE = faker.Faker()
pytestmark = [
    pytest.mark.django_db,
]


@pytest.fixture
def mocked_b2b_org_attach(mocker):
    """Mock the org attachment call."""

    return mocker.patch("b2b.api.add_user_org_membership", return_value=True)


@pytest.mark.parametrize(
    (
        "has_start",
        "has_end",
    ),
    [
        (True, True),
        (True, False),
        (False, True),
        (False, False),
    ],
)
def test_create_single_course_run(mocker, contract_ready_course, has_start, has_end):
    """Test that a single course run is created correctly for a contract."""

    now_time = now_in_utc()
    mocker.patch("b2b.api.now_in_utc", return_value=now_time)
    mocker.patch("openedx.tasks.clone_courserun.delay")

    contract = factories.ContractPageFactory(
        contract_start=FAKE.past_datetime(tzinfo=ZoneInfo(settings.TIME_ZONE))
        if has_start
        else None,
        contract_end=FAKE.future_datetime(tzinfo=ZoneInfo(settings.TIME_ZONE))
        if has_end
        else None,
    )
    (source_course, _) = contract_ready_course
    [(run, product)] = create_contract_run(contract, source_course)

    assert run.course == source_course
    assert run.run_tag == B2B_RUN_TAG_FORMAT.format(
        run_idx=1, year=now_time.year, contract_id=contract.id
    )
    assert run.contract_group_ids == {contract.id}

    if has_start:
        assertable_start = date_to_datetime(contract.contract_start, settings.TIME_ZONE)
    else:
        assertable_start = now_time
    assert run.start_date == assertable_start
    assert run.enrollment_start == assertable_start
    assert run.certificate_available_date == assertable_start

    if has_end:
        assert run.end_date == date_to_datetime(
            contract.contract_end, settings.TIME_ZONE
        )
        assert run.enrollment_end == date_to_datetime(
            contract.contract_end, settings.TIME_ZONE
        )
    else:
        assert run.end_date is None
        assert run.enrollment_end is None

    assert product.purchasable_object == run


@pytest.mark.parametrize(
    (
        "run_contract",
        "apply_code",
    ),
    [
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    ],
)
def test_b2b_basket_validation(user, run_contract, apply_code):
    """
    Test that a basket is validated correctly for B2B contracts.

    Basically, if the user is adding a product that links to a course run that
    is also linked to a contract, we need to have also applied the discount code
    that matches the product, or we shouldn't be allowed to buy it.

    The truth table for this should be:

    | run_contract | apply_code | result |
    |--------------|------------|--------|
    | False        | False      | True   |
    | False        | True       | True   |
    | True         | False      | False  |
    | True         | True       | True  |
    """

    product = ProductFactory.create()
    discount = UnlimitedUseDiscountFactory.create()
    discount_product = DiscountProduct.objects.create(
        discount=discount, product=product
    )
    discount_product.save()
    discount.products.add(discount_product)

    if run_contract:
        contract = factories.ContractPageFactory.create()

        product.purchasable_object.b2b_contracts.add(contract)
        product.purchasable_object.b2b_only = True
        product.purchasable_object.save()
        product.refresh_from_db()
        discount.b2b_contract = contract
        discount.save()

    basket = create_basket(user, [product])

    if apply_code:
        redemption = BasketDiscount(
            redemption_date=now_in_utc(),
            redeemed_by=user,
            redeemed_discount=discount,
            redeemed_basket=basket,
        )

        redemption.save()
        basket.refresh_from_db()

    active_contracts = get_active_contracts_from_basket_items(basket)
    check_result = validate_basket_for_b2b_purchase(basket, active_contracts)

    if run_contract and not apply_code:
        # User is trying to buy something that's linked to a contract but hasn't
        # applied the code, so this should be false.
        assert check_result is False
    else:
        assert check_result is True


def test_b2b_basket_validation_requires_contract_code(user):
    """A discount for the product that isn't the contract's code doesn't count."""

    contract = factories.ContractPageFactory.create()
    run = CourseRunFactory.create(b2b_only=True, b2b_contracts=[contract])
    product = ProductFactory.create(purchasable_object=run)
    discount = UnlimitedUseDiscountFactory.create()
    DiscountProduct.objects.create(discount=discount, product=product)

    basket = create_basket(user, [product])
    BasketDiscount.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=user,
        redeemed_discount=discount,
        redeemed_basket=basket,
    )

    assert (
        validate_basket_for_b2b_purchase(
            basket, get_active_contracts_from_basket_items(basket)
        )
        is False
    )


@pytest.mark.parametrize(
    (
        "is_managed",
        "has_price",
        "has_learner_cap",
        "update_change_price",
        "update_no_price",
        "update_membership",
    ),
    [
        (False, False, False, False, False, False),
        (False, False, True, False, False, False),
        (False, True, False, False, False, False),
        (False, True, True, False, False, False),
        (True, False, False, False, False, False),
        (True, False, True, False, False, False),
        (True, True, False, False, False, False),
        (True, True, True, False, False, False),
        (False, False, False, True, False, False),
        (False, False, True, True, False, False),
        (False, True, False, True, False, False),
        (False, True, True, True, False, False),
        (False, False, False, False, True, False),
        (False, False, True, False, True, False),
        (True, False, False, True, False, False),
        (True, False, True, True, False, False),
        (True, True, False, True, False, False),
        (True, True, True, True, False, False),
        (True, True, False, False, False, True),
        (True, True, True, False, False, True),
        (False, False, False, False, False, True),
        (False, False, True, False, False, True),
        (False, True, False, False, False, True),
        (False, True, True, False, False, True),
    ],
)
def test_ensure_enrollment_codes(  # noqa: PLR0913
    mocker,
    contract_ready_course,
    is_managed,
    has_price,
    has_learner_cap,
    update_change_price,
    update_no_price,
    update_membership,
):
    """
    Test that the enrollment codes are created correctly for a contract.

    This tests scenarios where contract data changes, which should also change
    the discounts that are created.

    These are the scenarios in order (run each with a learner cap and without):
    - Just create fixed-price $0 discounts for non-sso contract
    - Just create discounts for contract price for non-sso contract
    - Just create fixed-price $0 discounts for sso contract
    - Just create discounts for contract price for sso contract
    - fixed-price $0 discount to random new price
    - priced discount to new price discount
    - fixed-price $0 discount to no price - this should be a no-op
    - sso fixed-price $0 discount to random new price
    - sso price discount to new price discount
    - sso price discount to non-sso - should also no-op
    - non-sso fixed-price $0 discount to sso - should remove all discounts
    - non-sso price to sso - should no-op
    """

    mocker.patch("openedx.tasks.clone_courserun.delay")
    mocked_ensure_call = mocker.patch("b2b.tasks.queue_enrollment_code_check.delay")
    max_learners = FAKE.random_int(min=1, max=15) if has_learner_cap else None
    price = FAKE.random_int(min=1, max=100) if has_price else None
    assert_price = price if price else Decimal(0)

    contract = factories.ContractPageFactory(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED
        if is_managed
        else CONTRACT_MEMBERSHIP_CODE,
        enrollment_fixed_price=price,
        max_learners=max_learners,
    )
    (course, _) = contract_ready_course

    assert contract.get_discounts().count() == 0

    [(_, product)] = create_contract_run(contract, course, queue_codes=True)
    assert mocked_ensure_call.called

    ensure_enrollment_codes_exist(contract)

    if is_managed and not has_price:
        assert contract.get_discounts().count() == 0
    else:
        assert (
            contract.get_discounts().count() == max_learners if has_learner_cap else 1
        )

    for code in contract.get_discounts():
        assert code.amount == assert_price
        assert code.products.filter(product=product).exists()
        if has_learner_cap:
            assert code.redemption_type == REDEMPTION_TYPE_ONE_TIME
        else:
            assert code.redemption_type == REDEMPTION_TYPE_UNLIMITED

    # If the contract is updated later, the codes should also be updated accordingly.
    # Specifically:
    # - If we've changed the price, the discounts should also change amounts.
    # - If we've removed the price, the discounts should be set to 0.
    # - If we've set the price to zero and changed to SSO integration, we should
    #   no longer have discounts.
    if update_no_price or update_membership or update_change_price:
        if update_change_price:
            price = FAKE.random_int(min=1, max=100)
            assert_price = price if price else Decimal(0)
            contract.enrollment_fixed_price = price
        if update_no_price:
            contract.enrolment_fixed_price = None
        if update_membership:
            contract.membership_type = (
                CONTRACT_MEMBERSHIP_CODE if is_managed else CONTRACT_MEMBERSHIP_MANAGED
            )

        contract.save()
        ensure_enrollment_codes_exist(contract)

        if update_no_price and update_membership and not is_managed:
            # This is the last case, so we shouldn't have discounts now.
            # Test on our flags, not the contract, so we can make sure the contract
            # is also correct.
            assert contract.get_discounts().count() == 0
        else:
            # Otherwise we're really just making sure the price is updated.
            for code in contract.get_discounts():
                assert code.amount == assert_price
                assert code.products.filter(product=product).exists()


def test_ensure_enrollment_codes_clears_extras():
    """Test that ensure_enrollment_codes clears extra codes."""

    contract = ContractPageFactory.create(
        max_learners=10,
        membership_type=CONTRACT_MEMBERSHIP_CODE,
    )
    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)
    product = ProductFactory.create(purchasable_object=run)

    created, updated, errors = ensure_enrollment_codes_exist(contract)

    assert created == 10
    assert updated == 0
    assert errors == 0

    random_extra_code = UnlimitedUseDiscountFactory.create(b2b_contract=contract)
    DiscountProduct.objects.create(discount=random_extra_code, product=product)

    assert contract.get_discounts().count() == 11

    created, updated, errors = ensure_enrollment_codes_exist(contract)

    assert created == 0
    assert updated == 11  # it updates all of them, then removes things
    assert errors == 1

    assert contract.get_discounts().count() == 10


def test_b2b_basket_validation_code_for_free_member_contract(user):
    """
    On a run shared with a priced contract, a code for the free contract the
    user belongs to is enough.
    """

    free_contract = factories.ContractPageFactory.create(enrollment_fixed_price=0)
    priced_contract = factories.ContractPageFactory.create(enrollment_fixed_price=50)
    user.b2b_contracts.add(free_contract)
    run = CourseRunFactory.create(
        b2b_only=True, b2b_contracts=[free_contract, priced_contract]
    )
    product = ProductFactory.create(purchasable_object=run)
    discount = UnlimitedUseDiscountFactory.create(b2b_contract=free_contract)
    DiscountProduct.objects.create(discount=discount, product=product)

    basket = create_basket(user, [product])
    BasketDiscount.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=user,
        redeemed_discount=discount,
        redeemed_basket=basket,
    )

    assert (
        validate_basket_for_b2b_purchase(
            basket, get_active_contracts_from_basket_items(basket)
        )
        is True
    )


def test_ensure_enrollment_codes_shared_run():
    """Contracts that share a course run should each get their own codes."""

    contracts = ContractPageFactory.create_batch(
        2, max_learners=3, membership_type=CONTRACT_MEMBERSHIP_CODE
    )
    run = CourseRunFactory.create(b2b_only=True, b2b_contracts=contracts)
    ProductFactory.create(purchasable_object=run)

    for contract in contracts:
        assert ensure_enrollment_codes_exist(contract) == (3, 0, 0)

    pools = [set(contract.get_discounts()) for contract in contracts]

    assert [len(pool) for pool in pools] == [3, 3]
    assert pools[0].isdisjoint(pools[1])
    for contract, pool in zip(contracts, pools, strict=True):
        assert {code.b2b_contract for code in pool} == {contract}
        assert all(list(code.b2b_contracts()) == [contract] for code in pool)

    # Running it again for one contract leaves the other's codes alone.
    assert ensure_enrollment_codes_exist(contracts[0]) == (0, 3, 0)
    assert set(contracts[1].get_discounts()) == pools[1]


@pytest.mark.parametrize("user_authenticated", [True, False])
@pytest.mark.parametrize("user_in_contract", [True, False])
@pytest.mark.parametrize("user_has_valid_edx_user", [True, False])
@pytest.mark.parametrize("product_in_contract", [True, False])
@pytest.mark.parametrize("price_is_zero", [True, False])
@pytest.mark.parametrize("cart_has_products", [True, False])
@pytest.mark.parametrize("cart_has_discounts", [True, False])
def test_create_b2b_enrollment(  # noqa: PLR0913, C901, PLR0915
    mocker,
    contract_ready_course,
    settings,
    user_authenticated,
    user_in_contract,
    user_has_valid_edx_user,
    product_in_contract,
    price_is_zero,
    cart_has_products,
    cart_has_discounts,
):
    """
    Test B2B enrollment generation.

    create_b2b_enrollment should check that we're allowed to enroll in the B2B
    courserun, and then create and process a basket for the user. If there's an
    enrollment code, it should use one. If the price specified is non-zero, that
    should be caught by the enrollment code.
    """

    mocker.patch("openedx.tasks.clone_courserun.delay")
    mocker.patch("openedx.api.enroll_in_edx_course_runs")
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    mocker.patch("hubspot_sync.tasks.sync_deal_with_hubspot.apply_async")
    mocker.patch("hubspot_sync.tasks.sync_cart_add_event_with_hubspot.apply_async")
    if not user_has_valid_edx_user:
        mocked_create_user = mocker.patch("openedx.api._create_edx_user_request")
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "a token"  # noqa: S105
    settings.OPENEDX_SERVICE_WORKER_USERNAME = "a username"

    contract = factories.ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
        enrollment_fixed_price=Decimal(0)
        if price_is_zero
        else FAKE.pydecimal(left_digits=2, right_digits=2, positive=True),
    )
    (course, _) = contract_ready_course
    [(run, product)] = create_contract_run(contract, course, queue_codes=True)

    if not product_in_contract:
        # just create something random - this is like someone fuzzing the API
        product = ProductFactory.create()

    if user_authenticated:
        user = UserFactory.create()
        if user_in_contract:
            user.b2b_contracts.add(contract)
            user.save()

        if not user_has_valid_edx_user:
            user.openedx_users.all().delete()

        assert Basket.objects.filter(user=user).count() == 0

        if cart_has_products:
            # create a basket - we should clear it out
            existing_basket = BasketFactory.create(user=user)
            BasketItemFactory(basket=existing_basket)

            if cart_has_discounts:
                # also put discounts in it!
                random_discount = UnlimitedUseDiscountFactory.create()
                BasketDiscount.objects.create(
                    redemption_date=now_in_utc(),
                    redeemed_by=user,
                    redeemed_discount=random_discount,
                    redeemed_basket=existing_basket,
                )

    else:
        user = AnonymousUser()

    # the request itself doesn't matter - we just need an object with a user in it
    request = RequestFactory().get("/")
    request.user = user

    result = create_b2b_enrollment(request, product)

    assert "result" in result

    if user_authenticated:
        # You should not have a basket by default. If you do, we should clear it
        # when you hit the enroll API.
        if not user_in_contract or not product_in_contract:
            assert_test = 1 if cart_has_products else 0
            assert Basket.objects.filter(user=user).count() == assert_test

        if not product_in_contract:
            assert result["result"] == USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH
            return

        if not user_in_contract:
            assert result["result"] == USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH
            return

        if not price_is_zero:
            # Success, other than the price. We should bounce the user to the cart
            # page if the price isn't zero.
            assert result["result"] == USER_MSG_TYPE_B2B_ERROR_REQUIRES_CHECKOUT
            assert Basket.objects.filter(user=user).count() == 1
            test_basket = Basket.objects.filter(user=user).get()
            assert test_basket.basket_items.filter(product=product).exists()
            my_run_qs = CourseRunEnrollment.objects.filter(
                user=user, run=run, active=True
            )
            assert my_run_qs.count() == 0
            return

        # This is the success state.
        assert result["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS
        assert Basket.objects.filter(user=user).count() == 0

        if not user_has_valid_edx_user:
            mocked_create_user.assert_called()

        my_run_qs = CourseRunEnrollment.objects.filter(user=user, run=run, active=True)
        assert my_run_qs.count() == 1
        my_run = my_run_qs.first()
        assert my_run
        assert my_run.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    else:
        assert result["result"] == USER_MSG_TYPE_B2B_DISALLOWED


@pytest.mark.parametrize(
    ("program_in_contract", "program_exists"),
    [
        (True, True),
        (False, True),
        (True, False),
    ],
)
def test_enroll_in_program_for_b2b(program_in_contract, program_exists):
    """
    Test _enroll_in_program_for_b2b creates a ProgramEnrollment when valid.

    Should create a ProgramEnrollment only when the program exists and belongs
    to the same contract as the course run. Should skip gracefully otherwise.
    """
    contract = factories.ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
    )
    program = ProgramFactory.create() if program_exists else None
    program_id = program.readable_id if program else "nonexistent-program"

    if program_in_contract and program_exists:
        ContractProgramItem.objects.create(
            contract=contract, program=program, sort_order=0
        )

    user = UserFactory.create()
    course = CourseFactory.create()
    run = CourseRunFactory.create(course=course, b2b_only=True)
    run.b2b_contracts.add(contract)

    product = ProductFactory.create(purchasable_object=run)

    _enroll_in_program_for_b2b(user, product, program_id, contract)

    if program_in_contract and program_exists:
        assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    else:
        assert ProgramEnrollment.objects.filter(user=user).count() == 0


@pytest.mark.parametrize(
    "run_exists",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize("source_run_exists", [True, False])
def test_create_contract_run(mocker, source_run_exists, run_exists):
    """
    Test creating runs for a contract.

    When we add courseware to a contract, we should check and create a run for
    the course. The run should have a readable ID in a known format. This should
    also queue up a course clone in edX.
    """

    contract = factories.ContractPageFactory.create()
    course = CourseFactory.create()
    mocked_clone_run = mocker.patch("openedx.tasks.clone_courserun.delay")

    if not source_run_exists:
        with pytest.raises(SourceCourseIncompleteError) as exc:
            create_contract_run(contract, course)

        assert "No source run found" in str(exc)
        return

    source_course_run_key = CourseKey.from_string(f"{course.readable_id}+SOURCE")
    source_run = CourseRunFactory.create(
        course=course,
        courseware_id=str(source_course_run_key),
        run_tag="SOURCE",
        is_source_run=True,
        language="en",
        is_primary_language=True,
    )

    target_course_id = create_contract_run_key(source_run, contract)

    if run_exists:
        # This behavior is different than it was
        # We used to raise an exception if this was the case - now we index the
        # runs, so we _can_ rerun things.
        collision_run = CourseRunFactory.create(
            course=course,
            courseware_id=target_course_id,
            run_tag=CourseKey.from_string(target_course_id).run,
            b2b_only=True,
            language="en",
            is_primary_language=True,
        )
        collision_run.b2b_contracts.add(contract)

        [(new_run, _)] = create_contract_run(contract, course)

        collision_key = CourseKey.from_string(collision_run.courseware_id)
        new_run_key = CourseKey.from_string(new_run.courseware_id)

        # If the run tag format changes then this will fail.
        collision_idx = collision_key.run[0]
        assert new_run_key.run[0] == str(int(collision_idx) + 1)
        return

    target_course_id = f"{target_course_id}_en"

    assert not course.courseruns.filter(courseware_id=target_course_id).exists()

    [(created_run, created_product)] = create_contract_run(contract, course)

    assert course.courseruns.filter(courseware_id=target_course_id).exists()
    assert created_run.courseware_id == target_course_id
    assert created_product.object_id == created_run.id
    assert settings.OPENEDX_COURSE_BASE_URL in created_run.courseware_url

    mocked_clone_run.assert_called_once_with(created_run.id, source_run.courseware_id)
    clone = CourseRunClone.objects.get(course_run=created_run)
    assert clone.status == COURSE_RUN_CLONE_STATUS_PENDING
    assert clone.source_courseware_id == source_run.courseware_id


def test_create_contract_run_falls_back_to_newest_non_b2b_run(mocker):
    """Without a designated source run, the newest non-B2B run is cloned."""

    contract = factories.ContractPageFactory.create()
    course = CourseFactory.create()
    mocked_clone_run = mocker.patch("openedx.tasks.clone_courserun.delay")
    older_run, newest_run = CourseRunFactory.create_batch(
        2, course=course, is_source_run=False, language="en"
    )

    [(created_run, _)] = create_contract_run(
        contract, course, require_designated_source_run=False
    )

    assert created_run.b2b_contracts.filter(pk=contract.id).exists()
    assert older_run.id < newest_run.id
    mocked_clone_run.assert_called_once_with(created_run.id, newest_run.courseware_id)


def test_create_contract_run_fallback_goes_by_b2b_only(mocker):
    """
    The fallback skips B2B-only runs. A public run stays eligible when it is
    attached to a contract.
    """

    contract = factories.ContractPageFactory.create()
    other_contract = factories.ContractPageFactory.create()
    course = CourseFactory.create()
    mocked_clone_run = mocker.patch("openedx.tasks.clone_courserun.delay")
    public_run = CourseRunFactory.create(
        course=course, is_source_run=False, language="en"
    )
    public_run.b2b_contracts.add(other_contract)
    CourseRunFactory.create(
        course=course, is_source_run=False, language="en", b2b_only=True
    )

    [(created_run, _)] = create_contract_run(
        contract, course, require_designated_source_run=False
    )

    mocked_clone_run.assert_called_once_with(created_run.id, public_run.courseware_id)


def test_create_contract_run_variants(mocker):
    """
    Test creating runs for a contract when there are variant runs.

    Variants should be created successfully, even if some of the variant options
    overlap (i.e. same language, same industry, etc.)
    """

    mocked_clone_run = mocker.patch("openedx.tasks.clone_courserun.delay")
    extra_variants = (
        (
            "en",
            "HC",
            "S",
        ),
        (
            "fr",
            "F",
            "S",
        ),
        (
            "fr",
            "HC",
            "S",
        ),
        (
            "fr",
            "",
            "",
        ),
    )

    contract = factories.ContractPageFactory.create()
    course = CourseFactory.create()

    source_course_run_key = CourseKey.from_string(f"{course.readable_id}+SOURCE")
    default_source_run = CourseRunFactory.create(
        course=course,
        courseware_id=str(source_course_run_key),
        run_tag="SOURCE",
        is_source_run=True,
        language="en",
        is_primary_language=True,
    )
    variant_source_runs = []
    for language, variant_industry, variant_length in extra_variants:
        SupportedVariant.objects.create(
            variant_object=course,
            language=language,
            variant_industry=variant_industry,
            variant_length=variant_length,
        )

        # Technically we'll format the created runs without dunders if there's a
        # blank but it's fine for the source run.
        variant_source_runs.append(
            CourseRunFactory.create(
                course=course,
                courseware_id=f"{source_course_run_key!s}_{language}_{variant_industry}_{variant_length}",
                run_tag="SOURCE",
                is_source_run=True,
                language=language,
                variant_industry=variant_industry,
                variant_length=variant_length,
            )
        )

    target_course_id = create_contract_run_key(default_source_run, contract)

    assert not course.courseruns.filter(
        courseware_id__startswith=target_course_id
    ).exists()

    create_contract_run(contract, course)
    mocked_clone_run.assert_called()

    assert (
        course.courseruns.filter(courseware_id__startswith=target_course_id).count()
        == 5
    )
    run_check_qs = course.courseruns.filter(b2b_contracts=contract)

    found_count = 0
    for language, variant_industry, variant_length in [
        (
            "en",
            "",
            "",
        ),
        *extra_variants,
    ]:
        found_it = False
        if run_check_qs.filter(
            language=language,
            variant_industry=variant_industry,
            variant_length=variant_length,
        ).exists():
            found_it = True
            found_count += 1

        assert found_it

    assert found_count == 5

    # Test reruns now - if we re-run create_contract_run, we should get a new
    # source of runs, but with a new starting run tag.

    # Side effect! Test the create_contract_run_key for this scenario too.
    target_course_id = create_contract_run_key(default_source_run, contract)
    target_course_id_key = CourseKey.from_string(target_course_id)
    assert target_course_id_key.run[0] == "2"

    create_contract_run(contract, course, no_reruns=False)
    mocked_clone_run.assert_called()

    assert course.courseruns.filter(b2b_contracts=contract).count() == 10
    run_check_qs = course.courseruns.filter(
        b2b_contracts=contract, courseware_id__startswith=target_course_id
    )

    found_count = 0
    for language, variant_industry, variant_length in [
        (
            "en",
            "",
            "",
        ),
        *extra_variants,
    ]:
        found_it = False
        if run_check_qs.filter(
            language=language,
            variant_industry=variant_industry,
            variant_length=variant_length,
        ).exists():
            found_it = True
            found_count += 1

        assert found_it

    assert found_count == 5


def test_b2b_reconcile_user_orgs():  # noqa: PLR0915
    """Test that we can get a list of B2B orgs from somewhere and fix a user's associations."""

    user = UserFactory.create()
    user_org_cache_key = B2B_USER_ORG_MEMBERSHIP_CACHE.format(user.global_id)

    organization_to_add = OrganizationPageFactory.create()
    organization_to_ignore = OrganizationPageFactory.create()
    organization_to_remove = OrganizationPageFactory.create()
    weird_organization = OrganizationPageFactory.create(sso_organization_id=None)

    assert user.b2b_contracts.count() == 0
    assert user.b2b_organizations.count() == 0

    # Step 1: pass in an org to a user that's not in anything
    # We should get back one addition, which is the org we're adding

    caches["redis"].delete(user_org_cache_key)
    added, removed = reconcile_user_orgs(
        user,
        [
            str(organization_to_add.sso_organization_id),
        ],
    )

    assert added == 1
    assert removed == 0

    user.refresh_from_db()
    assert user.b2b_organizations.count() == 1
    assert user.b2b_organizations.filter(pk=organization_to_add.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_ignore.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_remove.id).exists()

    # Step 2: Add an org through a back channel, and then reconcile
    # The org should be removed

    UserOrganization.objects.create(
        user=user, organization=organization_to_remove, keep_until_seen=False
    )

    assert user.b2b_organizations.count() == 2

    caches["redis"].delete(user_org_cache_key)
    added, removed = reconcile_user_orgs(
        user,
        [
            str(organization_to_add.sso_organization_id),
        ],
    )

    assert added == 0
    assert removed == 1

    user.refresh_from_db()
    assert user.b2b_organizations.count() == 1
    assert user.b2b_organizations.filter(pk=organization_to_add.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_ignore.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_remove.id).exists()

    # Step 3: Add the remove org, but set the flag so it should be kept now.

    UserOrganization.objects.create(
        user=user, organization=organization_to_remove, keep_until_seen=True
    )

    assert user.b2b_organizations.count() == 2

    caches["redis"].delete(user_org_cache_key)
    added, removed = reconcile_user_orgs(
        user,
        [
            str(organization_to_add.sso_organization_id),
        ],
    )

    assert added == 0
    assert removed == 0

    user.refresh_from_db()
    assert user.b2b_organizations.count() == 2
    assert user.b2b_organizations.filter(pk=organization_to_add.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_ignore.id).exists()
    assert user.b2b_organizations.filter(pk=organization_to_remove.id).exists()

    # Step 3.5: now reconcile with the remove org, we should clear the flag

    caches["redis"].delete(user_org_cache_key)
    added, removed = reconcile_user_orgs(
        user,
        [
            str(organization_to_add.sso_organization_id),
            str(organization_to_remove.sso_organization_id),
        ],
    )

    assert added == 0
    assert removed == 0

    user.refresh_from_db()
    assert user.b2b_organizations.count() == 2
    assert user.b2b_organizations.filter(pk=organization_to_add.id).exists()
    assert not user.b2b_organizations.filter(pk=organization_to_ignore.id).exists()
    assert user.b2b_organizations.filter(pk=organization_to_remove.id).exists()

    # Step 4: add the weird org that doesn't have a UUID
    # Legacy non-manged orgs won't have a UUID, so we should leave them alone

    UserOrganization.objects.create(
        user=user, organization=weird_organization, keep_until_seen=False
    )

    caches["redis"].delete(user_org_cache_key)
    added, removed = reconcile_user_orgs(
        user,
        [
            str(organization_to_add.sso_organization_id),
            str(organization_to_remove.sso_organization_id),
        ],
    )

    assert added == 0
    assert removed == 0

    user.refresh_from_db()
    assert user.b2b_organizations.count() == 3
    assert user.b2b_organizations.filter(pk=weird_organization.id).exists()


def test_reconcile_user_orgs_empty_cache_is_a_hit(django_assert_num_queries):
    """Test that a cached empty org list counts as a cache hit, not a miss."""

    user = UserFactory.create()
    user_org_cache_key = B2B_USER_ORG_MEMBERSHIP_CACHE.format(user.global_id)
    caches["redis"].set(user_org_cache_key, [])

    with django_assert_num_queries(0):
        added, removed = reconcile_user_orgs(user, [])

    assert added == 0
    assert removed == 0

    # A payload that doesn't match the cache still reconciles
    org = OrganizationPageFactory.create()

    added, removed = reconcile_user_orgs(user, [str(org.sso_organization_id)])

    assert added == 1
    assert caches["redis"].get(user_org_cache_key) == [
        (str(org.sso_organization_id), True)
    ]


def test_reconcile_user_orgs_stale_session():
    """
    Test that reconciliation is skipped for a session that's older than the
    newest one we've seen for the user.
    """

    user = UserFactory.create()
    user_org_cache_key = B2B_USER_ORG_MEMBERSHIP_CACHE.format(user.global_id)
    latest_session_cache_key = B2B_USER_LATEST_SESSION_CACHE.format(user.global_id)

    org_1, org_2 = OrganizationPageFactory.create_batch(2)
    org_3 = OrganizationPageFactory.create(sso_organization_id=None)
    user.b2b_organizations.add(org_3)

    assert user.b2b_organizations.count() == 1

    old_session = int((now_in_utc() - timedelta(minutes=120)).timestamp())
    new_session = int(now_in_utc().timestamp())

    # Older session, first one we've seen - this should reconcile
    added, removed = reconcile_user_orgs(
        user, [str(org_1.sso_organization_id)], session_auth_time=old_session
    )

    assert added == 1
    assert removed == 0
    assert caches["redis"].get(latest_session_cache_key) == old_session
    assert user.b2b_organizations.count() == 2

    # Newer session with another org - this should reconcile and move the mark
    added, removed = reconcile_user_orgs(
        user,
        [
            str(org_1.sso_organization_id),
            str(org_2.sso_organization_id),
        ],
        session_auth_time=new_session,
    )

    assert added == 1
    assert removed == 0
    assert caches["redis"].get(latest_session_cache_key) == new_session
    assert user.b2b_organizations.count() == 3

    # The older session comes back with its stale (empty) org list. Nothing
    # should change, even with the org membership cache cleared.
    caches["redis"].delete(user_org_cache_key)

    added, removed = reconcile_user_orgs(user, [], session_auth_time=old_session)

    assert added == 0
    assert removed == 0
    assert caches["redis"].get(latest_session_cache_key) == new_session
    assert user.b2b_organizations.count() == 3

    # A different user's sessions are tracked separately
    other_user = UserFactory.create()

    added, removed = reconcile_user_orgs(
        other_user, [str(org_1.sso_organization_id)], session_auth_time=old_session
    )

    assert added == 1
    assert other_user.b2b_organizations.count() == 1


@pytest.mark.parametrize(
    "update_an_org",
    [
        True,
        False,
    ],
)
def test_b2b_reconcile_keycloak_orgs(mocker, update_an_org):
    """Test reconciliation of Keycloak orgs to OrganizationPages."""

    class MockedOrgModel:
        """A mocked organization model."""

        orgs = []

        def list(self):
            """Return a list of fake orgs."""

            return self.orgs

        def list_all(self, page_size=None, **kwargs):  # noqa: ARG002
            """
            Return every fake org.

            reconcile_keycloak_orgs pages rather than calling list, because
            Keycloak's collection endpoints answer with 10 results when no max
            is given and a drift reconciler that sees a first page is not a
            reconciler.
            """

            return self.orgs

    org_model = MockedOrgModel()
    org_model.orgs = factories.OrganizationRepresentationFactory.create_batch(3)

    if update_an_org:
        existing_org = factories.OrganizationPageFactory.create()
        org_model.orgs.append(
            factories.OrganizationRepresentationFactory(
                id=str(existing_org.sso_organization_id),
                name="We changed the name",
                alias="changedKey",
                description="A new description",
            )
        )

    if not OrganizationIndexPage.objects.exists():
        factories.OrganizationIndexPageFactory.create()
    mocker.patch(
        "b2b.keycloak_admin_api.KeycloakAdminModel",
        return_value=org_model,
        autospec=True,
    )
    mocker.patch("b2b.keycloak_admin_api.bootstrap_client")

    created, updated = reconcile_keycloak_orgs()

    assert created == 3
    assert updated == (0 if not update_an_org else 1)

    org_pages = OrganizationPage.objects.filter(
        sso_organization_id__in=[mocked_org.id for mocked_org in org_model.orgs]
    ).all()

    assert len(org_pages) == (3 if not update_an_org else 4)

    found_count = 0

    for org_page in org_pages:
        for org in org_model.orgs:
            if str(org.id) == str(org_page.sso_organization_id):
                assert org_page.title == org.name
                if not update_an_org:
                    assert org_page.org_key == org.alias
                assert org_page.description == org.description
                found_count += 1

            if update_an_org and str(org_page.sso_organization_id) == str(
                existing_org.sso_organization_id
            ):
                assert org_page.title == "We changed the name"
                assert org_page.org_key != "changedKey"

    assert found_count == (3 if not update_an_org else 4)

    # An adopted org needs an onboarding record too, so orgs that arrived this
    # way show up in the same place as the ones the provisioning API made.
    assert all(
        org_page.onboarding.state == ONBOARDING_STATE_ORG_CREATED
        for org_page in org_pages
    )


def test_reconcile_bad_keycloak_org(mocker):
    """Test that reconciliation works when there's bad data"""

    existing_org_page = factories.OrganizationPageFactory.create()
    org = factories.OrganizationRepresentationFactory.create(
        alias=existing_org_page.org_key
    )

    if not OrganizationIndexPage.objects.exists():
        factories.OrganizationIndexPageFactory.create()

    page, _ = reconcile_single_keycloak_org(org)

    with pytest.raises(ValidationError) as exc:
        page.save()

    assert "Organization with this Org key already exists." in str(exc)


def test_reconcile_keycloak_org_without_description():
    """Test that reconciliation works when Keycloak org has no description"""

    if not OrganizationIndexPage.objects.exists():
        factories.OrganizationIndexPageFactory.create()

    # Test with None description (new org)
    org = factories.OrganizationRepresentationFactory.create(description=None)
    page, created = reconcile_single_keycloak_org(org)
    assert created is True
    assert page.description == ""

    parent_org_page = OrganizationIndexPage.objects.first()
    parent_org_page.add_child(instance=page)
    page.save()  # Should not raise IntegrityError

    # Test updating an existing org with None description
    org_update = factories.OrganizationRepresentationFactory.create(
        id=org.id, name="Updated Name", description=None
    )
    page_updated, created_update = reconcile_single_keycloak_org(org_update)
    assert created_update is False
    assert page_updated.description == ""
    page_updated.save()  # Should not raise IntegrityError


def test_user_add_b2b_org(mocked_b2b_org_attach):
    """Ensure adding a user to an organization works as expected."""

    orgs = OrganizationPageFactory.create_batch(2)
    user = UserFactory.create()

    # New-style ones
    contract_auto = ContractPageFactory.create(
        organization=orgs[0],
        membership_type="auto",
        title="Contract Auto",
        name="Contract Auto",
    )
    contract_managed = ContractPageFactory.create(
        organization=orgs[0],
        membership_type="managed",
        title="Contract Managed",
        name="Contract Managed",
    )
    contract_code = ContractPageFactory.create(
        organization=orgs[0],
        membership_type="code",
        title="Contract Enrollment Code",
        name="Contract Enrollment Code",
    )

    process_add_org_membership(user, orgs[0])

    # We should now be in the auto and managed contracts
    # but not the other one.

    user.refresh_from_db()
    assert user.b2b_contracts.count() == 2
    assert user.b2b_organizations.filter(pk=orgs[0].id).exists()
    assert (
        user.b2b_contracts.filter(
            pk__in=[
                contract_auto.id,
                contract_managed.id,
            ]
        ).count()
        == 2
    )
    assert (
        user.b2b_contracts.filter(
            pk__in=[
                contract_code.id,
            ]
        ).count()
        == 0
    )


@pytest.mark.skip
def test_user_remove_b2b_org(mocked_b2b_org_attach):
    """Ensure removing a user from an org also clears the appropriate contracts."""

    orgs = OrganizationPageFactory.create_batch(2)
    user = UserFactory.create()

    # New-style ones
    contract_auto = ContractPageFactory.create(
        organization=orgs[0],
        membership_type="auto",
        title="Contract Auto",
        name="Contract Auto",
    )
    contract_managed = ContractPageFactory.create(
        organization=orgs[0],
        membership_type="managed",
        title="Contract Managed",
        name="Contract Managed",
    )
    contract_code = ContractPageFactory.create(
        organization=orgs[1],
        membership_type="code",
        title="Contract Enrollment Code",
        name="Contract Enrollment Code",
    )

    managed_ids = [
        contract_auto.id,
        contract_managed.id,
    ]
    unmanaged_ids = [
        contract_code.id,
    ]

    process_add_org_membership(user, orgs[0])
    process_add_org_membership(user, orgs[1])

    user.b2b_contracts.add(contract_code)
    user.save()

    user.refresh_from_db()

    assert user.b2b_contracts.count() == 5

    process_remove_org_membership(user, orgs[1])

    assert user.b2b_contracts.filter(id__in=managed_ids).count() == 3
    assert user.b2b_contracts.filter(id__in=unmanaged_ids).count() == 0

    process_remove_org_membership(user, orgs[0])

    # we should have no contracts now since we're no longer in any orgs

    assert user.b2b_contracts.count() == 0


def test_b2b_contract_removal_keeps_enrollments(mocked_b2b_org_attach):
    """Ensure that removing a user from a B2B contract leaves their enrollments alone."""

    org = OrganizationPageFactory.create()
    user = UserFactory.create()

    contract_auto = ContractPageFactory.create(
        organization=org,
        membership_type="auto",
        title="Contract Auto",
        name="Contract Auto",
    )

    courserun = CourseRunFactory.create(b2b_only=True)
    courserun.b2b_contracts.add(contract_auto)

    process_add_org_membership(user, org)

    CourseRunEnrollmentFactory(
        user=user,
        run=courserun,
    )

    user.refresh_from_db()

    assert courserun.enrollments.filter(user=user).count() == 1

    process_remove_org_membership(user, org)

    assert courserun.enrollments.filter(user=user).count() == 1


@pytest.mark.parametrize("has_id", [None, uuid4()])
def test_b2b_org_attach_calls_keycloak(mocked_b2b_org_attach, has_id):
    """Test that attaching a user to an org calls Keycloak successfully."""

    org = OrganizationPageFactory.create(sso_organization_id=has_id)
    user = UserFactory.create()

    membership = process_add_org_membership(user, org)

    mocked_b2b_org_attach.assert_called() if has_id else mocked_b2b_org_attach.assert_not_called()
    assert (membership.added_to_keycloak_at is not None) is bool(has_id)


@pytest.mark.parametrize(
    "error",
    [
        HTTPError(response=Response()),
        RequestsConnectionError(),
        OAuthError(error="invalid_client"),
        KeycloakAdminImproperlyConfiguredError("KEYCLOAK_MEMBERSHIP_CLIENT_ID"),
    ],
    ids=["http", "unreachable", "token", "settings"],
)
def test_b2b_org_attach_failure_leaves_the_member_for_the_push(mocker, caplog, error):
    """
    A member Keycloak refused still gets the org's contracts and has no
    timestamp, so the periodic push retries Keycloak.
    """

    attach = mocker.patch("b2b.api.add_user_org_membership", side_effect=error)
    add_contracts = mocker.patch("b2b.models.OrganizationPage.add_user_contracts")
    user = UserFactory.create()

    membership = process_add_org_membership(
        user,
        OrganizationPageFactory.create(sso_organization_id=uuid4()),
        keep_until_seen=True,
    )

    attach.assert_called_once()
    add_contracts.assert_called_once_with(user)
    membership.refresh_from_db()
    assert membership.keep_until_seen is True
    assert membership.added_to_keycloak_at is None
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.exc_info[1] is error


def test_b2b_org_attach_unexpected_error_keeps_contracts(mocker):
    """An unexpected Keycloak error propagates, but contracts are already added."""

    error = ValueError("token response is not a JSON object")
    mocker.patch("b2b.api.add_user_org_membership", side_effect=error)
    add_contracts = mocker.patch("b2b.models.OrganizationPage.add_user_contracts")
    user = UserFactory.create()
    org = OrganizationPageFactory.create(sso_organization_id=uuid4())

    with pytest.raises(ValueError, match="JSON object"):
        process_add_org_membership(user, org, keep_until_seen=True)

    add_contracts.assert_called_once_with(user)
    membership = UserOrganization.objects.get(user=user, organization=org)
    assert membership.added_to_keycloak_at is None


@pytest.mark.parametrize(
    ("run_exists", "import_succeeds"),
    [
        (True, True),  # Run exists, import call should not be made
        (False, True),  # Run doesn't exist, import succeeds
        (False, False),  # Run doesn't exist, import fails
    ],
)
def test_import_and_create_contract_run(mocker, run_exists, import_succeeds):
    """
    Test import_and_create_contract_run function.

    This function should:
    1. Check if the course run already exists
    2. If not, import it from edX using import_courserun_from_edx
    3. Create a contract run using the existing or imported run
    """
    # Setup test data
    contract = ContractPageFactory.create()
    department1 = DepartmentFactory.create(name="Engineering", slug="engineering")
    department2 = DepartmentFactory.create(name="Science", slug="science")
    departments = [department1, department2]

    course_run_id = "course-v1:MITx+6.00x+2T2023"

    # Mock the create_contract_run function
    mock_create_contract_run = mocker.patch("b2b.api.create_contract_run")
    mock_run = mocker.Mock()
    mock_course = mocker.Mock()
    mock_run.course = mock_course
    mock_product = mocker.Mock()
    mock_create_contract_run.return_value = [(mock_run, mock_product)]

    if run_exists:
        # Create a mock existing run
        existing_run = CourseRunFactory.create(courseware_id=course_run_id)

        # Test the case where run exists
        [result] = import_and_create_contract_run(
            contract=contract,
            course_run_id=course_run_id,
            departments=departments,
        )

        # Should use existing run and call create_contract_run
        mock_create_contract_run.assert_called_once_with(
            contract,
            existing_run.course,
            skip_edx=False,
            require_designated_source_run=False,
            org_prefix=None,
            filter_variants=None,
        )
        assert result == (mock_run, mock_product)
    else:
        # Mock import_courserun_from_edx
        mock_import = mocker.patch("courses.api.import_courserun_from_edx")

        if import_succeeds:
            # Mock successful import
            imported_run = mocker.Mock()
            imported_course = mocker.Mock()
            imported_run.course = imported_course
            mock_import.return_value = (imported_run, None, None)

            [result] = import_and_create_contract_run(
                contract=contract,
                course_run_id=course_run_id,
                departments=departments,
                live=True,
                create_cms_page=True,
            )

            # Verify import was called with correct parameters
            mock_import.assert_called_once_with(
                course_key=course_run_id,
                live=True,
                use_specific_course=None,
                departments=departments,
                create_depts=False,
                block_countries=None,
                price=None,
                create_cms_page=True,
                publish_cms_page=False,
                include_in_learn_catalog=False,
                ingest_content_files_for_ai=True,
                is_source_run=True,
            )

            # Verify create_contract_run was called with imported run
            mock_create_contract_run.assert_called_once_with(
                contract,
                imported_course,
                skip_edx=False,
                require_designated_source_run=False,
                org_prefix=None,
                filter_variants=None,
            )
            assert result == (mock_run, mock_product)
        else:
            # Mock failed import
            mock_import.return_value = None

            with pytest.raises(
                ValueError, match=r"Import and create contract run for .* failed"
            ):
                import_and_create_contract_run(
                    contract=contract,
                    course_run_id=course_run_id,
                    departments=departments,
                )

            mock_import.assert_called_once()
            mock_create_contract_run.assert_not_called()


def test_import_and_create_contract_run_with_all_kwargs(mocker):
    """Test import_and_create_contract_run with all possible keyword arguments."""
    contract = ContractPageFactory.create()
    departments = [DepartmentFactory.create()]
    course_run_id = "course-v1:MITx+6.00x+2T2023"

    # Mock import since run doesn't exist
    mock_import = mocker.patch("courses.api.import_courserun_from_edx")
    imported_run = mocker.Mock()
    imported_course = mocker.Mock()
    imported_run.course = imported_course
    mock_import.return_value = (imported_run, None, None)

    # Mock create_contract_run
    mock_create_contract_run = mocker.patch("b2b.api.create_contract_run")
    mock_run = mocker.Mock()
    mock_product = mocker.Mock()
    mock_create_contract_run.return_value = [(mock_run, mock_product)]

    # Test with all kwargs
    [result] = import_and_create_contract_run(
        contract=contract,
        course_run_id=course_run_id,
        departments=departments,
        live=False,
        use_specific_course="MITx+6.001x",
        create_depts=True,
        block_countries=["CN", "IR"],
        create_cms_page=False,
        publish_cms_page=True,
        include_in_learn_catalog=True,
        ingest_content_files_for_ai=False,
        skip_edx=True,
        require_designated_source_run=True,
    )

    # Verify import was called with all parameters
    mock_import.assert_called_once_with(
        course_key=course_run_id,
        live=False,
        use_specific_course="MITx+6.001x",
        departments=departments,
        create_depts=True,
        block_countries=["CN", "IR"],
        price=None,
        create_cms_page=False,
        publish_cms_page=True,
        include_in_learn_catalog=True,
        ingest_content_files_for_ai=False,
        is_source_run=True,
    )

    # Verify create_contract_run was called with kwargs
    mock_create_contract_run.assert_called_once_with(
        contract,
        imported_course,
        skip_edx=True,
        require_designated_source_run=True,
        org_prefix=None,
        filter_variants=None,
    )

    assert result == (mock_run, mock_product)


def test_import_and_create_contract_run_with_string_departments(mocker):
    """Test import_and_create_contract_run with department names as strings."""
    contract = ContractPageFactory.create()

    # Create departments and use their names as strings
    dept1 = DepartmentFactory.create(name="Engineering")
    dept2 = DepartmentFactory.create(name="Science")
    departments = [dept1.name, dept2.name]

    course_run_id = "course-v1:MITx+6.00x+2T2023"

    # Create existing run to avoid import path
    existing_run = CourseRunFactory.create(courseware_id=course_run_id)

    # Mock create_contract_run
    mock_create_contract_run = mocker.patch("b2b.api.create_contract_run")
    mock_run = mocker.Mock()
    mock_product = mocker.Mock()
    mock_create_contract_run.return_value = [(mock_run, mock_product)]

    [result] = import_and_create_contract_run(
        contract=contract,
        course_run_id=course_run_id,
        departments=departments,
    )

    # Should work with string department names
    mock_create_contract_run.assert_called_once_with(
        contract,
        existing_run.course,
        skip_edx=False,
        require_designated_source_run=False,
        org_prefix=None,
        filter_variants=None,
    )
    assert result == (mock_run, mock_product)


def test_get_runs_without_products():
    """Test that a run without products is caught by the validator."""

    contract = ContractPageFactory.create()

    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)

    assert run in get_contract_runs_without_products(contract)


def test_get_contract_products_with_bad_pricing():
    """Test that products that have bad pricing are caught by the validator."""

    contract = ContractPageFactory.create(enrollment_fixed_price=19)

    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)

    product = ProductFactory.create(price=76, purchasable_object=run)

    assert product in get_contract_products_with_bad_pricing(contract)


def test_ensure_contract_run_products():
    """Test that a run without products is caught by the validator."""

    contract = ContractPageFactory.create()

    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)

    created_products = ensure_contract_run_products(contract)

    assert len(created_products) == 1
    assert created_products[0].purchasable_object == run


@pytest.mark.parametrize(
    "is_b2b_only",
    [
        True,
        False,
    ],
)
def test_ensure_contract_run_pricing(is_b2b_only):
    """Test that runs with bad pricing get fixed."""

    bad_price = Decimal(76)
    contract = ContractPageFactory.create(enrollment_fixed_price=19)

    run = CourseRunFactory.create(b2b_only=is_b2b_only)
    run.b2b_contracts.add(contract)

    with reversion.create_revision():
        product = ProductFactory.create(price=bad_price, purchasable_object=run)

    ensure_contract_run_pricing(contract)

    product.refresh_from_db()
    assert product.price == (
        contract.enrollment_fixed_price if is_b2b_only else bad_price
    )

    product_version = reversion.models.Version.objects.get_for_object(product).first()
    assert product_version.field_dict["price"] == (
        contract.enrollment_fixed_price if is_b2b_only else bad_price
    )


def test_remove_extra_codes():
    """
    Test that extra codes are removed for a contract/product as we expect.

    If there are too many codes for the product, it should remove the extras.
    It should additionally remove them from the _end_ of the list because the
    b2b_codes output command grabs the codes in database order.
    """

    contract = ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_CODE,
        max_learners=5,
    )
    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)

    product = ProductFactory.create(price=76, purchasable_object=run)

    ensure_enrollment_codes_exist(contract)

    codes_we_should_keep = [
        code.discount_code for code in contract.get_discounts().all()
    ]

    assert len(codes_we_should_keep) == 5

    more_codes = OneTimeDiscountFactory.create_batch(5, b2b_contract=contract)

    for code in more_codes:
        DiscountProduct.objects.create(discount=code, product=product)

    assert contract.get_discounts().count() == 10

    # Just testing the extra code culling - don't want to run the whole stack

    removed_count = _handle_extra_enrollment_codes(contract, product)

    assert removed_count == 5

    codes_we_have = [code.discount_code for code in contract.get_discounts().all()]

    for code in codes_we_have:
        assert code in codes_we_should_keep


def test_create_contract_run_key():
    """Test that contract course run keys are generated properly."""

    contract = ContractPageFactory.create()
    course = CourseFactory.create()
    source_run_key = CourseKey.from_string(f"{course.readable_id}+SOURCE")
    source_run = CourseRunFactory.create(
        course=course, courseware_id=str(source_run_key), run_tag="SOURCE"
    )

    year = now_in_utc().year
    contract_id = contract.id
    run_idx = "1"

    new_course_key = CourseKey.from_string(
        create_contract_run_key(source_run, contract)
    )

    assert (
        new_course_key.org
        == f"{contract.organization.org_key_prefix}{contract.organization.org_key}"
    )
    assert new_course_key.course == source_run_key.course
    assert new_course_key.run == B2B_RUN_TAG_FORMAT.format(
        run_idx=run_idx, contract_id=contract_id, year=year
    )

    courserun = CourseRunFactory.create(
        course=course, courseware_id=str(new_course_key), run_tag=new_course_key.run
    )

    # Test index incrementing - first, naturally

    run_idx = "2"

    new_course_key = CourseKey.from_string(
        create_contract_run_key(source_run, contract)
    )

    assert (
        new_course_key.org
        == f"{contract.organization.org_key_prefix}{contract.organization.org_key}"
    )
    assert new_course_key.course == source_run_key.course
    assert new_course_key.run == B2B_RUN_TAG_FORMAT.format(
        run_idx=run_idx, contract_id=contract_id, year=year
    )

    # Now, test when we've manually adjusted the index

    out_of_sequence_run_tag = CourseKey.from_string(courserun.courseware_id)
    _, run_tag_remainder = out_of_sequence_run_tag.run.split("T")
    courserun.courseware_id = f"course-v1:{out_of_sequence_run_tag.org}+{out_of_sequence_run_tag.course}+99T{run_tag_remainder}"
    courserun.run_tag = f"99T{run_tag_remainder}"

    courserun.save()

    run_idx = "100"

    new_course_key = CourseKey.from_string(
        create_contract_run_key(source_run, contract)
    )

    assert (
        new_course_key.org
        == f"{contract.organization.org_key_prefix}{contract.organization.org_key}"
    )
    assert new_course_key.course == source_run_key.course
    assert new_course_key.run == B2B_RUN_TAG_FORMAT.format(
        run_idx=run_idx, contract_id=contract_id, year=year
    )

    next_year = now_in_utc() + timedelta(days=366)

    with freezegun.freeze_time(next_year):
        # If it's next year, the index should become 1 again.
        run_idx = "1"

        new_course_key = CourseKey.from_string(
            create_contract_run_key(source_run, contract)
        )

        assert (
            new_course_key.org
            == f"{contract.organization.org_key_prefix}{contract.organization.org_key}"
        )
        assert new_course_key.course == source_run_key.course
        assert new_course_key.run == B2B_RUN_TAG_FORMAT.format(
            run_idx=run_idx, contract_id=contract_id, year=next_year.year
        )


@pytest.mark.parametrize("language", ["pt_PT", "it_IT", "tr_TR"])
def test_create_contract_run_key_language_with_t(language):
    """
    The run index increments past a contract run whose language code has a "T".

    create_contract_run appends the language to the courseware ID's run, so the
    ID of an existing run looks like 1T5C2026_pt_PT.
    """

    contract = ContractPageFactory.create()
    course = CourseFactory.create()
    source_run = CourseRunFactory.create(
        course=course,
        courseware_id=f"{course.readable_id}+SOURCE",
        run_tag="SOURCE",
        language=language,
    )

    first_key = CourseKey.from_string(create_contract_run_key(source_run, contract))
    CourseRunFactory.create(
        course=course,
        courseware_id=f"{first_key}_{language}",
        run_tag=first_key.run,
        language=language,
    )

    second_key = CourseKey.from_string(create_contract_run_key(source_run, contract))

    assert second_key.run == B2B_RUN_TAG_FORMAT.format(
        run_idx=2, contract_id=contract.id, year=now_in_utc().year
    )


@pytest.mark.parametrize(
    ("org_key_prefix", "org_prefix", "expected_prefix"),
    [
        ("UAI_", None, "UAI_"),
        ("", None, ""),
        ("B2B_", None, "B2B_"),
        ("UAI_", "", ""),
        ("", "B2B_", "B2B_"),
    ],
)
def test_create_contract_run_key_prefix(org_key_prefix, org_prefix, expected_prefix):
    """None uses the organization's prefix, and a blank prefix means no prefix."""

    contract = ContractPageFactory.create(organization__org_key_prefix=org_key_prefix)
    course = CourseFactory.create()
    source_run = CourseRunFactory.create(
        course=course,
        courseware_id=f"{course.readable_id}+SOURCE",
        run_tag="SOURCE",
    )

    new_course_key = CourseKey.from_string(
        create_contract_run_key(source_run, contract, org_prefix=org_prefix)
    )

    assert new_course_key.org == f"{expected_prefix}{contract.organization.org_key}"


def test_apply_available_discount_seat_limit():
    """
    Test that the internal _apply_available_discount function works as expected.

    This should find an applicable discount to apply to the order. For a
    seat-limited contract, this should be an unused discount linked to the
    product in the cart. For an unlimited seat contract, this is the discount
    linked to the product (ignoring use). If there's not a discount, then we
    should make one if there's sufficient seats available.
    """

    contract = factories.ContractPageFactory.create(
        max_learners=2,
        membership_type=CONTRACT_MEMBERSHIP_CODE,
    )
    contract_runs = CourseRunFactory.create_batch(2, b2b_only=True)
    for contract_run in contract_runs:
        contract_run.b2b_contracts.add(contract)
    user_orgs = factories.UserOrganizationFactory.create_batch(
        3, organization=contract.organization
    )

    products = ensure_contract_run_products(contract)
    ensure_enrollment_codes_exist(contract)

    assert contract.get_discounts().count() == 4

    # For this we care about redemptions for enrollment, so we need to create
    # some orders and throw some discounts on them.

    for uo in user_orgs[:2]:
        user = uo.user

        for product in products:
            order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
            discount = (
                contract.get_unused_discounts()
                .filter(products__product=product)
                .first()
            )
            DiscountRedemption.objects.create(
                redemption_date=now_in_utc(),
                redeemed_by=user,
                redeemed_discount=discount,
                redeemed_order=order,
            )
            CourseRunEnrollment.objects.create(
                run=product.purchasable_object, active=True, user=user
            )

    assert contract.get_unused_discounts().count() == 0

    # The _apply_available_discount function doesn't check for seats - space is
    # expected to be checked before this gets called. So we should have just one
    # new discount.

    basket = Basket.objects.create(user=user_orgs[2].user)
    request = RequestFactory()
    request.user = user_orgs[2].user

    # Test the validate step

    user_orgs[2].user.b2b_contracts.add(contract)
    user_orgs[2].user.save()

    result = _validate_b2b_enrollment_prerequisites(user_orgs[2].user, products[0])

    # We've added the user to the contract - the seat limit is exceeded but because
    # we manually did it above this should return successfully.
    assert result == contract

    # Calling this directly should result in a new discount being created.

    _apply_available_discount(request, products[0], basket, contract)

    assert contract.get_discounts().count() == 5


@pytest.mark.parametrize(
    "existing_discounts",
    [
        True,
        False,
    ],
)
def test_apply_available_discount_unlimited_seats(existing_discounts):
    """
    Test that the internal _apply_available_discount function works as expected.

    The other half of the above test - this checks for proper operation when the
    contract has unlimited seats.
    """

    contract = factories.ContractPageFactory.create(
        max_learners=0,
        membership_type=CONTRACT_MEMBERSHIP_CODE,
    )
    contract_runs = CourseRunFactory.create_batch(2, b2b_only=True)
    for run in contract_runs:
        run.b2b_contracts.add(contract)
    user_orgs = factories.UserOrganizationFactory.create_batch(
        3, organization=contract.organization
    )

    products = ensure_contract_run_products(contract)
    assert products

    if existing_discounts:
        # Testing for existing discounts means we should create some orders where
        # the discount is used, to make sure we don't end up with extras.

        ensure_enrollment_codes_exist(contract)

        assert contract.get_discounts().count() == 2

        for uo in user_orgs[:2]:
            user = uo.user

            for product in products:
                order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
                discount = (
                    contract.get_discounts().filter(products__product=product).first()
                )
                DiscountRedemption.objects.create(
                    redemption_date=now_in_utc(),
                    redeemed_by=user,
                    redeemed_discount=discount,
                    redeemed_order=order,
                )
                CourseRunEnrollment.objects.create(
                    run=product.purchasable_object, active=True, user=user
                )

    assert contract.get_unused_discounts().count() == 0

    # The _apply_available_discount function doesn't check for seats - space is
    # expected to be checked before this gets called. So we should have just one
    # new discount.

    basket = Basket.objects.create(user=user_orgs[2].user)
    request = RequestFactory()
    request.user = user_orgs[2].user

    # Test the validate step

    user_orgs[2].user.b2b_contracts.add(contract)
    user_orgs[2].user.save()

    result = _validate_b2b_enrollment_prerequisites(user_orgs[2].user, products[0])

    # We've added the user to the contract - the seat limit is exceeded but because
    # we manually did it above this should return successfully.
    assert result == contract

    _apply_available_discount(request, products[0], basket, contract)

    assert contract.get_discounts().count() == (2 if existing_discounts else 1)


# ---- Multi-language create_contract_run tests ----


def test_create_contract_run_multi_language(mocker):
    """create_contract_run produces one run+product per language source run."""
    mocker.patch("openedx.tasks.clone_courserun.delay")
    contract = ContractPageFactory.create()
    SupportedVariant.objects.create(
        variant_object=contract,
        language="zh_CN",
    )
    course = CourseFactory.create()
    SupportedVariant.objects.create(
        variant_object=course,
        language="zh_CN",
        b2b_only=True,
    )
    CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        language="en",
        is_source_run=True,
        courseware_id=f"{course.readable_id}+1T2026-en",
        is_primary_language=True,
    )
    CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        language="zh_CN",
        is_source_run=True,
        courseware_id=f"{course.readable_id}+1T2026-zh",
    )
    results = create_contract_run(contract, course, require_designated_source_run=True)
    assert len(results) == 2
    languages = {run.language for run, _ in results}
    assert languages == {"en", "zh_CN"}
    # Each result should have a distinct product
    products = [product for _, product in results]
    assert len({p.id for p in products}) == 2


def test_create_contract_run_multi_language_propagates_language(mocker):
    """The new contract run inherits the language from its source run."""
    mocker.patch("openedx.tasks.clone_courserun.delay")
    contract = ContractPageFactory.create()
    course = CourseFactory.create()
    CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        language="en",
        is_primary_language=True,
        is_source_run=True,
        courseware_id=f"{course.readable_id}+1T2026-en",
    )
    results = create_contract_run(contract, course)
    assert len(results) == 1
    run, _ = results[0]
    assert run.language == "en"
    assert run.is_primary_language is True


@pytest.mark.parametrize("in_contract", ["no", "first", "second", "both"])
def test_create_contract_run_duplicate_language_source_raises(mocker, in_contract):
    """
    Test that you can't create two source runs with the same run tag and language.

    This is enforced in application code (see
    ``CourseRun.validate_b2b_contract_group_uniqueness``) so trying to do this
    should fail, unless the runs are in different contracts (or one is in a
    contract and the other isn't).
    """
    contract = None if in_contract == "no" else ContractPageFactory.create()
    course = CourseFactory.create()
    first_run = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        language="en",
        is_source_run=True,
        is_primary_language=True,
        courseware_id=f"{course.readable_id}+1T2026-en",
    )
    if in_contract in ["first", "both"]:
        first_run.b2b_only = True
        first_run.save()
        first_run.b2b_contracts.add(contract)

    second_run = CourseRunFactory.build(
        course=course,
        run_tag="1T2026",
        language="en",
        is_source_run=True,
        courseware_id=f"{course.readable_id}+1T2026-en-copy",
    )

    if in_contract == "both":
        second_run.b2b_only = True
        second_run.save()

        with pytest.raises(ValidationError):
            second_run.b2b_contracts.add(contract)
    elif in_contract == "no":
        # Both runs are public, so re-validating the existing row surfaces the
        # collision.
        with pytest.raises(ValidationError):
            second_run.save()
    else:
        if in_contract == "second":
            second_run.b2b_only = True
            second_run.save()
            second_run.b2b_contracts.add(contract)
        second_run.save()


def test_create_contract_run_single_language_legacy(mocker):
    """A course with one source run (no language set) returns a one-element list."""
    mocker.patch("openedx.tasks.clone_courserun.delay")
    contract = ContractPageFactory.create()
    course = CourseFactory.create()

    contract.variant_options.all().delete()
    course.possible_variant_sets.all().delete()

    CourseRunFactory.create(
        course=course,
        language="",
        is_source_run=True,
        courseware_id=f"{course.readable_id}+SOURCE",
    )
    results = create_contract_run(contract, course, require_designated_source_run=True)
    assert len(results) == 1
    run, product = results[0]
    assert run.contract_group_ids == {contract.id}
    assert product.object_id == run.id


def test_get_source_course_runs_no_variants():
    """Test that _get_source_runs returns properly when there aren't any variants."""

    course = CourseFactory.create()

    main_source_course = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        is_source_run=True,
        language="en",
        is_primary_language=True,
        variant_industry="",
        variant_length="",
    )

    CourseRunFactory.create_batch(3, course=course, is_source_run=False)

    source_runs = _get_source_runs_for_course(course)

    assert source_runs.count() == 1
    source_run = source_runs.first()
    assert source_run
    assert source_run.id == main_source_course.id


@pytest.mark.parametrize(
    "variant_runs_exist",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "use_filter",
    [
        True,
        False,
    ],
)
def test_get_source_course_runs_with_variants(variant_runs_exist, use_filter):
    """Test that _get_source_runs returns properly when there aren't any variants."""

    course = CourseFactory.create()
    SupportedVariant.objects.create(
        variant_object=course,
        language="fr",
    )
    SupportedVariant.objects.create(
        variant_object=course,
        language="de_DE",
        variant_industry="HC",
        variant_length="F",
    )

    variant_filter = None
    if use_filter:
        contract = factories.ContractPageFactory.create()
        SupportedVariant.objects.create(
            variant_object=contract,
            language="hi",
        )
        SupportedVariant.objects.create(
            variant_object=contract,
            language="de_DE",
            variant_industry="HC",
            variant_length="F",
        )
        variant_filter = contract.variant_options.all()

    main_source_course = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        is_source_run=True,
        language="en",
        is_primary_language=True,
        variant_industry="",
        variant_length="",
    )

    CourseRunFactory.create_batch(3, course=course, is_source_run=False)

    if variant_runs_exist:
        variant_1 = CourseRunFactory.create(
            course=course,
            run_tag="1T2026",
            is_source_run=True,
            language="fr",
            is_primary_language=False,
            variant_industry="",
            variant_length="",
        )
        variant_2 = CourseRunFactory.create(
            course=course,
            run_tag="1T2026",
            is_source_run=True,
            language="de_DE",
            is_primary_language=False,
            variant_industry="HC",
            variant_length="F",
        )

    source_runs = _get_source_runs_for_course(course, filter_variants=variant_filter)

    if variant_runs_exist and not use_filter:
        assert (
            source_runs.filter(
                id__in=[main_source_course.id, variant_1.id, variant_2.id]
            ).count()
            == 3
        )
        return
    elif variant_runs_exist and use_filter:
        assert (
            source_runs.filter(
                id__in=[main_source_course.id, variant_1.id, variant_2.id]
            ).count()
            == 2
        )
        return

    # At this point - even if we have the filter, there aren't variant runs to
    # pull, so this should return just the main one.

    assert source_runs.count() == 1
    source_run = source_runs.first()
    assert source_run
    assert source_run.id == main_source_course.id


@pytest.mark.parametrize(
    "filter_type",
    [
        "ignore_langs",
        "only_lang",
    ],
)
def test_get_source_course_runs_with_variants_lang_filter(filter_type):
    """
    Test that _g_s_c_r's ignore_langs and only_lang flags work.

    These were implemented in sort of a liminal space in between just translation
    support and contract variants. They're still useful filters though, especially
    for non-B2B stuff, so make sure they also still work.
    """

    course = CourseFactory.create()
    SupportedVariant.objects.create(
        variant_object=course,
        language="fr",
    )
    SupportedVariant.objects.create(
        variant_object=course,
        language="de_DE",
        variant_industry="HC",
        variant_length="F",
    )
    main_source_course = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        is_source_run=True,
        language="en",
        is_primary_language=True,
        variant_industry="",
        variant_length="",
    )
    variant_1 = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        is_source_run=True,
        language="fr",
        is_primary_language=False,
        variant_industry="",
        variant_length="",
    )
    variant_2 = CourseRunFactory.create(
        course=course,
        run_tag="1T2026",
        is_source_run=True,
        language="de_DE",
        is_primary_language=False,
        variant_industry="HC",
        variant_length="F",
    )

    if filter_type == "ignore_langs":
        source_runs = _get_source_runs_for_course(course, ignore_langs=True)
    else:
        source_runs = _get_source_runs_for_course(course, only_lang="de_DE")

    assert source_runs.count() == 1
    assert (
        source_runs.filter(
            id__in=[main_source_course.id, variant_1.id, variant_2.id]
        ).count()
        == 1
    )

    returned_run = source_runs.first()
    assert returned_run

    if filter_type == "ignore_langs":
        assert returned_run.id == main_source_course.id
    else:
        assert returned_run.id == variant_2.id


@pytest.mark.parametrize("filter_type", ["filter_variants", "only_lang"])
def test_get_source_course_runs_no_matching_variants(filter_type):
    """No variant surviving the filters means no source run, not an IndexError."""

    course = CourseFactory.create()
    CourseRunFactory.create(
        course=course,
        is_source_run=True,
        language="en",
        is_primary_language=True,
        variant_industry="",
        variant_length="",
    )
    if filter_type == "filter_variants":
        contract = factories.ContractPageFactory.create()
        contract.variant_options.update(language="hi")
        kwargs = {"filter_variants": list(contract.variant_options.all())}
    else:
        kwargs = {"only_lang": "hi"}

    with pytest.raises(SourceCourseIncompleteError, match="No source run found"):
        _get_source_runs_for_course(course, **kwargs)


def test_get_user_b2b_organizations_no_orgs():
    """Returns an empty queryset when the user has no organization memberships."""
    user = UserFactory.create()

    result = get_user_b2b_organizations(user)

    assert result.count() == 0


def test_get_user_b2b_organizations_returns_user_org():
    """Returns the organization the user belongs to."""
    user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)

    result = get_user_b2b_organizations(user)

    assert result.count() == 1
    assert result.first() == user_org.organization


def test_get_user_b2b_organizations_excludes_other_users_orgs():
    """Does not return organizations the user is not a member of."""
    user = UserFactory.create()
    other_user = UserFactory.create()
    factories.UserOrganizationFactory.create(user=other_user)

    result = get_user_b2b_organizations(user)

    assert result.count() == 0


def test_get_user_b2b_organizations_multiple_orgs():
    """Returns all organizations the user belongs to."""
    user = UserFactory.create()
    user_org_1 = factories.UserOrganizationFactory.create(user=user)
    user_org_2 = factories.UserOrganizationFactory.create(user=user)

    result = get_user_b2b_organizations(user)

    assert result.count() == 2
    assert set(result.values_list("id", flat=True)) == {
        user_org_1.organization.id,
        user_org_2.organization.id,
    }


def test_get_user_b2b_organizations_prefetches_active_contracts():
    """Active contracts the user belongs to are available on _user_active_contracts."""
    user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)
    contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
        active=True,
    )
    user.b2b_contracts.add(contract)

    result = get_user_b2b_organizations(user)
    org = result.first()

    assert hasattr(org, "_user_active_contracts")
    assert len(org._user_active_contracts) == 1  # noqa: SLF001
    assert org._user_active_contracts[0] == contract  # noqa: SLF001


def test_get_user_b2b_organizations_excludes_inactive_contracts():
    """Inactive contracts are excluded from _user_active_contracts."""
    user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)
    contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
    )
    ContractPage.objects.filter(id=contract.id).update(active=False)
    user.b2b_contracts.add(contract)

    result = get_user_b2b_organizations(user)
    org = result.first()

    assert hasattr(org, "_user_active_contracts")
    assert len(org._user_active_contracts) == 0  # noqa: SLF001


def test_get_user_b2b_organizations_excludes_contracts_user_not_in():
    """Contracts on the org that the user is not a member of are excluded from _user_active_contracts."""
    user = UserFactory.create()
    other_user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)
    contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
        active=True,
    )
    other_user.b2b_contracts.add(contract)

    result = get_user_b2b_organizations(user)
    org = result.first()

    assert hasattr(org, "_user_active_contracts")
    assert len(org._user_active_contracts) == 0  # noqa: SLF001


def test_get_user_b2b_organizations_mixed_contracts():
    """Only active contracts the user belongs to appear in _user_active_contracts."""
    user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)
    active_contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
    )
    inactive_contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
    )
    ContractPage.objects.filter(id=inactive_contract.id).update(active=False)
    user.b2b_contracts.add(active_contract, inactive_contract)

    result = get_user_b2b_organizations(user)
    org = result.first()

    assert len(org._user_active_contracts) == 1  # noqa: SLF001
    assert org._user_active_contracts[0] == active_contract  # noqa: SLF001


def test_get_user_b2b_organizations_prefetches_contract_program_items():
    """ContractProgramItems are prefetched in sort order on _contract_program_ids."""
    user = UserFactory.create()
    user_org = factories.UserOrganizationFactory.create(user=user)
    contract = ContractPageFactory.create(
        organization=user_org.organization,
        parent=user_org.organization,
        active=True,
    )
    user.b2b_contracts.add(contract)
    program_1 = ProgramFactory.create()
    program_2 = ProgramFactory.create()
    item_1 = ContractProgramItem.objects.create(
        contract=contract, program=program_1, sort_order=1
    )
    item_2 = ContractProgramItem.objects.create(
        contract=contract, program=program_2, sort_order=2
    )

    result = get_user_b2b_organizations(user)
    org = result.first()
    fetched_contract = org._user_active_contracts[0]  # noqa: SLF001

    assert hasattr(fetched_contract, "_contract_program_ids")
    assert list(fetched_contract._contract_program_ids) == [item_1, item_2]  # noqa: SLF001


@pytest.mark.parametrize("change_status", [None, "", ENROLL_CHANGE_STATUS_UNENROLLED])
def test_enroll_prereqs_existing_enrollment(mocker, change_status):
    """
    Test that _validate_b2b_enrollment_prerequisites returns correctly if the
    user is already enrolled in the desired course.
    """

    contract = ContractPageFactory.create()
    run = CourseRunFactory.create(b2b_only=True)
    run.b2b_contracts.add(contract)
    product = ProductFactory.create(purchasable_object=run)

    user = UserFactory.create()
    user.b2b_contracts.add(contract)
    CourseRunEnrollmentFactory.create(
        run=run,
        user=user,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        change_status=change_status,
        active=(change_status != ENROLL_CHANGE_STATUS_UNENROLLED),
    )

    result = _validate_b2b_enrollment_prerequisites(user, product)

    if change_status == ENROLL_CHANGE_STATUS_UNENROLLED:
        assert result == contract
    else:
        assert result
        assert "result" in result
        assert result["result"] == USER_MSG_TYPE_B2B_ERROR_ALREADY_ENROLLED


@pytest.fixture
def overlapping_contracts():
    """
    Build two contracts with some shared and some unique resources.

    - run_a / program_a belong only to contract A
    - run_b / program_b belong only to contract B
    - run_ab / program_ab belong to both contracts
    - run_none / program_none aren't in any contract
    """

    contract_a, contract_b = factories.ContractPageFactory.create_batch(
        2, membership_type=CONTRACT_MEMBERSHIP_MANAGED, enrollment_fixed_price=0
    )

    runs = {
        "a": CourseRunFactory.create(b2b_only=True, b2b_contracts=[contract_a]),
        "b": CourseRunFactory.create(b2b_only=True, b2b_contracts=[contract_b]),
        "ab": CourseRunFactory.create(
            b2b_only=True, b2b_contracts=[contract_a, contract_b]
        ),
        "none": CourseRunFactory.create(),
    }
    with reversion.create_revision():
        products = {
            key: ProductFactory.create(purchasable_object=run, price=Decimal(0))
            for key, run in runs.items()
        }

    programs = {key: ProgramFactory.create() for key in ("a", "b", "ab", "none")}
    for key, contracts in (
        ("a", [contract_a]),
        ("b", [contract_b]),
        ("ab", [contract_a, contract_b]),
    ):
        for contract in contracts:
            ContractProgramItem.objects.create(
                contract=contract, program=programs[key], sort_order=0
            )

    return {
        "contracts": {"a": contract_a, "b": contract_b},
        "runs": runs,
        "products": products,
        "programs": programs,
    }


def _make_contract_user(contracts, keys):
    """Make a user that belongs to the specified contracts."""

    user = UserFactory.create()
    for key in keys:
        user.b2b_contracts.add(contracts[key])
    return user


@pytest.mark.parametrize(
    ("user_contracts", "run_key", "program_key", "expected"),
    [
        # Single overlap, no program
        (["a"], "a", None, "a"),
        (["b"], "ab", None, "b"),
        # User is in both, run only in one
        (["a", "b"], "a", None, "a"),
        (["a", "b"], "b", None, "b"),
        # Program in the same contract
        (["a"], "a", "a", "a"),
        (["a"], "a", "ab", "a"),
        # Program disambiguates a run that's in both contracts
        (["a", "b"], "ab", "a", "a"),
        (["a", "b"], "ab", "b", "b"),
        # Run disambiguates a program that's in both contracts
        (["a", "b"], "b", "ab", "b"),
    ],
)
def test_determine_contract_resolves_without_slug(
    overlapping_contracts, user_contracts, run_key, program_key, expected
):
    """With no contract slug, the single overlapping contract should be returned."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    product = overlapping_contracts["products"][run_key]
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _determine_contract_for_user_product(user, product, program=program)

    assert result == contracts[expected].id


@pytest.mark.parametrize(
    ("user_contracts", "run_key", "program_key", "failed_match"),
    [
        # User isn't in any contract
        ([], "a", None, "item"),
        # User is in a different contract than the run
        (["b"], "a", None, "item"),
        # Run isn't in a contract at all
        (["a", "b"], "none", None, "item"),
        # Run matches, program is in a contract the user isn't in
        (["a"], "a", "b", "program"),
        (["a"], "ab", "b", "program"),
    ],
)
def test_determine_contract_no_match_without_slug(
    overlapping_contracts, user_contracts, run_key, program_key, failed_match
):
    """If the user, run, and program don't share a contract, report which part failed."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    product = overlapping_contracts["products"][run_key]
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _determine_contract_for_user_product(user, product, program=program)

    assert result == {
        "result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH,
        "failed_match": failed_match,
    }


@pytest.mark.parametrize("contract_slug", [None, "not-a-real-contract"])
@pytest.mark.parametrize(
    ("run_key", "program_key"),
    [
        # Run is in both contracts, no program to narrow it down
        ("ab", None),
        # Run and program are both in both contracts
        ("ab", "ab"),
        # Run and program each match one of the user's contracts, but not the
        # same one - there's no single contract that covers everything
        ("a", "b"),
    ],
)
def test_determine_contract_ambiguous(
    overlapping_contracts, run_key, program_key, contract_slug
):
    """If the right contract can't be narrowed down to one, the result is ambiguous."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    product = overlapping_contracts["products"][run_key]
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _determine_contract_for_user_product(
        user, product, program=program, contract_slug=contract_slug
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_AMBIGUOUS_CONTRACT}


@pytest.mark.parametrize("slug_key", ["a", "b"])
@pytest.mark.parametrize("program_key", [None, "ab"])
def test_determine_contract_with_slug(overlapping_contracts, slug_key, program_key):
    """An explicit contract slug should pick that contract out of several valid ones."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    product = overlapping_contracts["products"]["ab"]
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _determine_contract_for_user_product(
        user, product, program=program, contract_slug=contracts[slug_key].slug
    )

    assert result == contracts[slug_key].id


@pytest.mark.parametrize(
    ("user_contracts", "run_key", "program_key"),
    [
        # User isn't in the specified contract
        (["b"], "ab", None),
        # Run isn't in the specified contract
        (["a", "b"], "b", None),
        # Program isn't in the specified contract
        (["a", "b"], "ab", "b"),
    ],
)
def test_determine_contract_with_slug_mismatch(
    overlapping_contracts, user_contracts, run_key, program_key
):
    """If any part of the transaction isn't in the specified contract, it should fail."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    product = overlapping_contracts["products"][run_key]
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _determine_contract_for_user_product(
        user, product, program=program, contract_slug=contracts["a"].slug
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT}


def test_determine_contract_unknown_slug_falls_back(overlapping_contracts):
    """A slug that doesn't match a contract should fall back to finding the overlap."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])

    result = _determine_contract_for_user_product(
        user, overlapping_contracts["products"]["a"], contract_slug="not-a-contract"
    )

    assert result == contracts["a"].id


@pytest.mark.parametrize("contract_slug", [None, "slug"])
def test_determine_contract_program_not_in_contract(
    overlapping_contracts, contract_slug
):
    """A program that isn't in any contract can't be used for a B2B enrollment."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])

    result = _determine_contract_for_user_product(
        user,
        overlapping_contracts["products"]["a"],
        program=overlapping_contracts["programs"]["none"],
        contract_slug=contracts["a"].slug if contract_slug else None,
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT}


def test_determine_contract_no_purchasable_object(mocker):
    """A product without a purchasable object is an error."""

    product = mocker.Mock(purchasable_object=None)

    with pytest.raises(ValueError, match="purchasable object"):
        _determine_contract_for_user_product(UserFactory.create(), product)


@pytest.mark.parametrize(
    ("user_contracts", "program_key", "slug_key", "expected"),
    [
        (["a"], "a", None, "a"),
        (["a", "b"], "b", None, "b"),
        (["a", "b"], "ab", "a", "a"),
        (["a", "b"], "ab", "b", "b"),
        (["a", "b"], "ab", None, USER_MSG_TYPE_B2B_ERROR_AMBIGUOUS_CONTRACT),
        (["b"], "a", None, USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH),
        (["a", "b"], "a", "b", USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT),
    ],
)
def test_determine_contract_program_product(
    overlapping_contracts, user_contracts, program_key, slug_key, expected
):
    """A product for a program should resolve against the program's contracts."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    with reversion.create_revision():
        product = ProductFactory.create(
            purchasable_object=overlapping_contracts["programs"][program_key]
        )

    result = _determine_contract_for_user_product(
        user, product, contract_slug=contracts[slug_key].slug if slug_key else None
    )

    if expected in contracts:
        assert result == contracts[expected].id
    else:
        assert result["result"] == expected


def test_validate_b2b_prereqs_program_product(overlapping_contracts):
    """An enrollable program in the user's contract should validate."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    program = overlapping_contracts["programs"]["ab"]
    program.live = True
    program.start_date = now_in_utc() - timedelta(days=1)
    program.enrollment_start = now_in_utc() - timedelta(days=1)
    program.enrollment_end = now_in_utc() + timedelta(days=30)
    program.save()
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=program)

    result = _validate_b2b_enrollment_prerequisites(
        user, product, contract_slug=contracts["b"].slug
    )

    assert result == contracts["b"]


@pytest.mark.parametrize("run_in_users_contract", [True, False])
def test_determine_contract_with_duplicate_slug(run_in_users_contract):
    """
    Contract slugs are only unique within an organization, so a slug can name
    contracts in two organizations. The resolved contract must be the one the
    user is actually in.
    """

    users_contract = factories.ContractPageFactory.create(slug="shared-slug")
    other_contract = factories.ContractPageFactory.create(slug="shared-slug")
    assert users_contract.organization != other_contract.organization

    run_contracts = [other_contract]
    if run_in_users_contract:
        run_contracts.append(users_contract)
    run = CourseRunFactory.create(b2b_only=True, b2b_contracts=run_contracts)
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=run)

    user = UserFactory.create()
    user.b2b_contracts.add(users_contract)

    result = _determine_contract_for_user_product(
        user, product, contract_slug="shared-slug"
    )

    if run_in_users_contract:
        assert result == users_contract.id
    else:
        assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT}


def test_validate_b2b_prereqs_duplicate_slug_other_org():
    """
    A user can't enroll through another organization's contract just because
    it has the same slug as their own.
    """

    users_contract = factories.ContractPageFactory.create(slug="shared-slug")
    other_contract = factories.ContractPageFactory.create(slug="shared-slug")
    run = CourseRunFactory.create(b2b_only=True, b2b_contracts=[other_contract])
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=run)

    user = UserFactory.create()
    user.b2b_contracts.add(users_contract)

    result = _validate_b2b_enrollment_prerequisites(
        user, product, contract_slug="shared-slug"
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT}


@pytest.mark.parametrize(
    ("run_key", "program_key", "slug_key", "expected"),
    [
        ("a", None, None, "a"),
        ("ab", "b", None, "b"),
        ("ab", None, "a", "a"),
        ("ab", "ab", "b", "b"),
    ],
)
def test_validate_b2b_prereqs_returns_contract(
    overlapping_contracts, run_key, program_key, slug_key, expected
):
    """When validation passes, the resolved contract object should be returned."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _validate_b2b_enrollment_prerequisites(
        user,
        overlapping_contracts["products"][run_key],
        program=program,
        contract_slug=contracts[slug_key].slug if slug_key else None,
    )

    assert isinstance(result, ContractPage)
    assert result == contracts[expected]


@pytest.mark.parametrize(
    ("user_contracts", "run_key", "program_key", "expected"),
    [
        (["b"], "a", None, USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH),
        (["a"], "a", "b", USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH),
        (["a", "b"], "ab", None, USER_MSG_TYPE_B2B_ERROR_AMBIGUOUS_CONTRACT),
        (["a", "b"], "a", "none", USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT),
    ],
)
def test_validate_b2b_prereqs_contract_errors(
    overlapping_contracts, user_contracts, run_key, program_key, expected
):
    """Contract resolution errors should be passed back out."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = _validate_b2b_enrollment_prerequisites(
        user, overlapping_contracts["products"][run_key], program=program
    )

    assert result["result"] == expected


@pytest.mark.parametrize("inactive_by", ["flag", "date"])
def test_validate_b2b_prereqs_inactive_contract(overlapping_contracts, inactive_by):
    """A contract that resolves but isn't active can't be enrolled in."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])

    if inactive_by == "flag":
        contracts["a"].active = False
    else:
        contracts["a"].contract_end = now_in_utc() - timedelta(days=1)
    contracts["a"].save()

    result = _validate_b2b_enrollment_prerequisites(
        user,
        overlapping_contracts["products"]["ab"],
        contract_slug=contracts["a"].slug,
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT}


def test_validate_b2b_prereqs_run_not_enrollable(overlapping_contracts):
    """A run in the contract whose enrollment period has closed isn't enrollable."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a"])
    run = overlapping_contracts["runs"]["a"]
    run.enrollment_end = now_in_utc() - timedelta(days=1)
    run.save()

    result = _validate_b2b_enrollment_prerequisites(
        user, overlapping_contracts["products"]["a"]
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NOT_ENROLLABLE}


def test_validate_b2b_prereqs_run_not_upgradable(overlapping_contracts):
    """A run in the contract that the user has an audit enrollment for and has an upgrade deadline in the past can't be upgraded."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a"])
    run = overlapping_contracts["runs"]["a"]
    run.upgrade_deadline = now_in_utc() - timedelta(days=1)
    run.save()
    CourseRunEnrollmentFactory.create(
        run=run,
        user=user,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        b2b_contract=contracts["a"],
    )

    result = _validate_b2b_enrollment_prerequisites(
        user, overlapping_contracts["products"]["a"]
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_NOT_ENROLLABLE}


def test_validate_b2b_prereqs_run_upgradable(overlapping_contracts):
    """A run in the contract that the user has an audit enrollment for and is upgradable (but not necessarily enrollable) can be upgraded."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a"])
    run = overlapping_contracts["runs"]["a"]
    run.upgrade_deadline = now_in_utc() + timedelta(days=1)
    run.enrollment_end = now_in_utc() - timedelta(days=1)
    run.save()
    CourseRunEnrollmentFactory.create(
        run=run,
        user=user,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        b2b_contract=contracts["a"],
    )

    result = _validate_b2b_enrollment_prerequisites(
        user, overlapping_contracts["products"]["a"]
    )

    assert result == contracts["a"]


def test_validate_b2b_prereqs_already_enrolled_other_contract(overlapping_contracts):
    """
    An existing verified enrollment in the run blocks a new enrollment, even if
    it was made through the user's other contract.
    """

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    CourseRunEnrollmentFactory.create(
        user=user,
        run=overlapping_contracts["runs"]["ab"],
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        b2b_contract=contracts["a"],
    )

    result = _validate_b2b_enrollment_prerequisites(
        user,
        overlapping_contracts["products"]["ab"],
        contract_slug=contracts["b"].slug,
    )

    assert result == {"result": USER_MSG_TYPE_B2B_ERROR_ALREADY_ENROLLED}


@pytest.fixture
def b2b_enrollment_mocks(mocker, settings):
    """Mock out the external calls that a B2B enrollment makes."""

    mocker.patch("openedx.api.enroll_in_edx_course_runs")
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    mocker.patch("hubspot_sync.tasks.sync_deal_with_hubspot.apply_async")
    mocker.patch("hubspot_sync.tasks.sync_cart_add_event_with_hubspot.apply_async")
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "a token"  # noqa: S105
    settings.OPENEDX_SERVICE_WORKER_USERNAME = "a username"


def _attach_bulk_discount(contract, product, amount=Decimal(0)):
    """
    Give the contract an unlimited fixed-price bulk code for the product.

    Without one, _apply_available_discount makes a code on the fly at the
    contract's own price.
    """

    discount = UnlimitedUseDiscountFactory.create(
        is_bulk=True,
        discount_type=DISCOUNT_TYPE_FIXED_PRICE,
        amount=amount,
        b2b_contract=contract,
    )
    DiscountProduct.objects.create(discount=discount, product=product)
    return discount


def _b2b_request(user):
    """Make a request for the user."""

    request = RequestFactory().get("/")
    request.user = user
    return request


@pytest.mark.parametrize("slug_key", ["a", "b"])
def test_create_b2b_enrollment_stores_contract(
    b2b_enrollment_mocks, overlapping_contracts, slug_key
):
    """
    Enrolling in a run that's in several contracts should record the chosen
    contract on the order line and on the resulting enrollment.
    """

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    run = overlapping_contracts["runs"]["ab"]
    product = overlapping_contracts["products"]["ab"]
    _attach_bulk_discount(contracts[slug_key], product)

    result = create_b2b_enrollment(
        _b2b_request(user), product, contract_slug=contracts[slug_key].slug
    )

    assert result["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS

    enrollment = CourseRunEnrollment.objects.get(user=user, run=run)
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert enrollment.b2b_contract == contracts[slug_key]

    line = Line.objects.get(order__purchaser=user, purchased_object_id=run.id)
    assert line.b2b_contract == contracts[slug_key]


def test_create_b2b_enrollment_with_program_stores_contract(
    b2b_enrollment_mocks, overlapping_contracts
):
    """
    The program should narrow the contract down, and both the course run and
    program enrollments should be linked to it.
    """

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    run = overlapping_contracts["runs"]["ab"]
    product = overlapping_contracts["products"]["ab"]
    program = overlapping_contracts["programs"]["b"]
    _attach_bulk_discount(contracts["b"], product)

    result = create_b2b_enrollment(
        _b2b_request(user), product, program_id=program.readable_id
    )

    assert result["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS
    assert (
        CourseRunEnrollment.objects.get(user=user, run=run).b2b_contract
        == contracts["b"]
    )
    assert (
        ProgramEnrollment.objects.get(user=user, program=program).b2b_contract
        == contracts["b"]
    )


def test_create_b2b_enrollment_single_contract_run(
    b2b_enrollment_mocks, overlapping_contracts
):
    """A run in one contract should be linked without a slug or pre-made discount."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    run = overlapping_contracts["runs"]["a"]

    result = create_b2b_enrollment(
        _b2b_request(user), overlapping_contracts["products"]["a"]
    )

    assert result["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS
    assert (
        CourseRunEnrollment.objects.get(user=user, run=run).b2b_contract
        == contracts["a"]
    )


def test_create_b2b_enrollment_requires_checkout_keeps_contract(
    b2b_enrollment_mocks, overlapping_contracts
):
    """If the user has to pay, the basket item should hold the chosen contract."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])
    run = overlapping_contracts["runs"]["ab"]
    product = overlapping_contracts["products"]["ab"]
    product.price = Decimal(100)
    product.save()
    _attach_bulk_discount(contracts["b"], product, amount=Decimal(50))

    result = create_b2b_enrollment(
        _b2b_request(user), product, contract_slug=contracts["b"].slug
    )

    assert result["result"] == USER_MSG_TYPE_B2B_ERROR_REQUIRES_CHECKOUT
    basket_item = Basket.objects.get(user=user).basket_items.get()
    assert basket_item.product == product
    assert basket_item.b2b_contract == contracts["b"]
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


@pytest.mark.parametrize(
    ("user_contracts", "run_key", "program_key", "contract_slug_key", "expected"),
    [
        (["a", "b"], "ab", None, None, USER_MSG_TYPE_B2B_ERROR_AMBIGUOUS_CONTRACT),
        (["b"], "a", None, None, USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH),
        (["a"], "a", "b", None, USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT_MATCH),
        (["a"], "ab", None, "b", USER_MSG_TYPE_B2B_ERROR_NO_CONTRACT),
    ],
)
def test_create_b2b_enrollment_contract_errors(  # noqa: PLR0913
    b2b_enrollment_mocks,
    overlapping_contracts,
    user_contracts,
    run_key,
    program_key,
    contract_slug_key,
    expected,
):
    """If the contract can't be resolved, nothing should be enrolled or put in the basket."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, user_contracts)
    program = overlapping_contracts["programs"][program_key] if program_key else None

    result = create_b2b_enrollment(
        _b2b_request(user),
        overlapping_contracts["products"][run_key],
        program_id=program.readable_id if program else None,
        contract_slug=contracts[contract_slug_key].slug if contract_slug_key else None,
    )

    assert result["result"] == expected
    assert not Basket.objects.filter(user=user).exists()
    assert not CourseRunEnrollment.all_objects.filter(user=user).exists()
    assert not ProgramEnrollment.all_objects.filter(user=user).exists()


def test_create_b2b_enrollment_multi_contract_run_without_discount(
    b2b_enrollment_mocks, overlapping_contracts
):
    """A run in several contracts should be enrollable once a contract is chosen."""

    contracts = overlapping_contracts["contracts"]
    user = _make_contract_user(contracts, ["a", "b"])

    result = create_b2b_enrollment(
        _b2b_request(user),
        overlapping_contracts["products"]["ab"],
        contract_slug=contracts["a"].slug,
    )

    assert result["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS


def test_reconcile_links_an_unlinked_page_to_the_keycloak_org_with_its_alias():
    """A legacy page shares its org_key with the realm alias; link it, don't duplicate."""

    legacy = factories.OrganizationPageFactory.create(
        org_key="UTK", sso_organization_id=None
    )
    org = factories.OrganizationRepresentationFactory.create(alias="utk")

    page, created = reconcile_single_keycloak_org(org)
    page.save()

    assert not created
    assert page.pk == legacy.pk
    assert str(page.sso_organization_id) == org.id
    assert page.org_key == "UTK"
    assert OrganizationPage.objects.filter(org_key__iexact="utk").count() == 1


@pytest.fixture
def reconcile_realm(mocker):
    """Run reconcile_keycloak_orgs against a mocked realm; returns the connection."""

    if not OrganizationIndexPage.objects.exists():
        factories.OrganizationIndexPageFactory.create()
    org_model = mocker.patch("b2b.api.get_keycloak_model").return_value
    connection = mocker.patch("b2b.api.KeycloakConnection").return_value

    def _reconcile(*keycloak_orgs):
        org_model.list_all.return_value = list(keycloak_orgs)
        return reconcile_keycloak_orgs()

    return _reconcile, connection


def test_reconcile_keeps_the_members_of_a_page_it_links(reconcile_realm):
    """Linking a page must not cost its members the org on their next request."""

    reconcile, connection = reconcile_realm
    legacy = factories.OrganizationPageFactory.create(
        org_key="UTK", sso_organization_id=None
    )
    members = factories.UserOrganizationFactory.create_batch(
        2, organization=legacy, keep_until_seen=False
    )
    org = factories.OrganizationRepresentationFactory.create(alias="utk")

    assert reconcile(org) == (0, 1)

    legacy.refresh_from_db()
    assert str(legacy.sso_organization_id) == org.id
    assert {
        call.args for call in connection.organizations.associate.call_args_list
    } == {
        ("members", legacy.sso_organization_id, member.user.global_id)
        for member in members
    }

    reconcile_user_orgs(members[0].user, [])
    assert UserOrganization.objects.filter(
        pk=members[0].pk, keep_until_seen=True
    ).exists()


def test_reconcile_pushes_members_added_to_a_previous_link(reconcile_realm):
    """A timestamp from an earlier Keycloak organization doesn't skip the push."""

    reconcile, connection = reconcile_realm
    legacy = factories.OrganizationPageFactory.create(
        org_key="UTK", sso_organization_id=None
    )
    member = factories.UserOrganizationFactory.create(
        organization=legacy, added_to_keycloak_at=now_in_utc()
    )
    org = factories.OrganizationRepresentationFactory.create(alias="utk")

    reconcile(org)

    legacy.refresh_from_db()
    connection.organizations.associate.assert_called_once_with(
        "members", legacy.sso_organization_id, member.user.global_id
    )


def test_reconcile_leaves_the_members_of_a_linked_page_alone(reconcile_realm):
    """Only the pass that links a page touches its members."""

    reconcile, connection = reconcile_realm
    linked = factories.OrganizationPageFactory.create()
    member = factories.UserOrganizationFactory.create(
        organization=linked, keep_until_seen=False
    )
    org = factories.OrganizationRepresentationFactory.create(
        id=str(linked.sso_organization_id)
    )

    assert reconcile(org) == (0, 1)

    connection.organizations.associate.assert_not_called()
    member.refresh_from_db()
    assert member.keep_until_seen is False


def test_reconcile_does_not_flag_members_when_the_link_fails(reconcile_realm, mocker):
    """The flag is set in the link's savepoint, so a failed save undoes it."""

    reconcile, connection = reconcile_realm
    legacy = factories.OrganizationPageFactory.create(
        org_key="UTK", sso_organization_id=None
    )
    member = factories.UserOrganizationFactory.create(
        organization=legacy, keep_until_seen=False
    )
    org = factories.OrganizationRepresentationFactory.create(alias="utk")
    mocker.patch.object(
        OrganizationPage, "save", side_effect=ValidationError("invalid page")
    )

    assert reconcile(org) == (0, 0)

    connection.organizations.associate.assert_not_called()
    member.refresh_from_db()
    assert member.keep_until_seen is False


def test_reconcile_does_not_link_by_alias_when_the_page_is_already_linked():
    """An org_key held by a page with a different Keycloak UUID is left alone."""

    existing = factories.OrganizationPageFactory.create(org_key="UTK")
    org = factories.OrganizationRepresentationFactory.create(alias="UTK")

    page, created = reconcile_single_keycloak_org(org)

    assert created
    assert page.pk is None
    existing.refresh_from_db()
    assert str(existing.sso_organization_id) != org.id


def test_reconcile_refuses_to_guess_between_two_unlinked_pages():
    """Two unlinked pages that differ only in case make the link ambiguous."""

    factories.OrganizationPageFactory.create(org_key="UTK", sso_organization_id=None)
    factories.OrganizationPageFactory.create(org_key="utk", sso_organization_id=None)
    org = factories.OrganizationRepresentationFactory.create(alias="utk")

    with pytest.raises(ValidationError, match="more than one unlinked"):
        reconcile_single_keycloak_org(org)


def test_reconcile_does_not_link_on_a_truncated_alias():
    """An alias longer than an org_key must not match a page by its first 30 characters."""

    unrelated = factories.OrganizationPageFactory.create(
        org_key="acme-corp-division-of-research", sso_organization_id=None
    )
    org = factories.OrganizationRepresentationFactory.create(
        alias="acme-corp-division-of-research-and-dev"
    )

    assert find_unlinked_page_for_alias(org.alias) is None
    unrelated.refresh_from_db()
    assert unrelated.sso_organization_id is None


def test_find_unlinked_page_for_alias_ignores_a_missing_alias():
    """Keycloak allows an organization with no alias; there is nothing to match."""

    factories.OrganizationPageFactory.create(sso_organization_id=None)

    assert find_unlinked_page_for_alias(None) is None


@pytest.fixture
def mocked_edx_upgrade_push(mocker):
    """Mock the task that pushes upgraded enrollments to edX."""

    return mocker.patch("b2b.api.push_upgraded_enrollments_to_edx.delay")


def _make_contract_with_courseware():
    """Make an auto contract with a public run and a program in it."""

    org = OrganizationPageFactory.create()
    contract = ContractPageFactory.create(organization=org, membership_type="auto")
    run = CourseRunFactory.create(b2b_contracts=[contract])
    program = ProgramFactory.create()
    ContractProgramItem(contract=contract, program=program).save(skip_run_creation=True)

    return org, contract, run, program


@pytest.mark.parametrize("attach_via", ["org", "contract", "reverse"])
def test_attach_upgrades_audit_enrollments(
    mocked_b2b_org_attach,
    mocked_edx_upgrade_push,
    django_capture_on_commit_callbacks,
    attach_via,
):
    """Joining a contract upgrades the user's audit enrollments in it."""

    org, contract, run, program = _make_contract_with_courseware()
    other_run = CourseRunFactory.create()
    user = UserFactory.create()

    run_enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        edx_enrolled=True,
    )
    other_enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=other_run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        edx_enrolled=True,
    )
    program_enrollment = ProgramEnrollmentFactory.create(
        user=user, program=program, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )

    with django_capture_on_commit_callbacks(execute=True):
        if attach_via == "org":
            process_add_org_membership(user, org)
        elif attach_via == "contract":
            user.b2b_contracts.add(contract)
        else:
            contract.users.add(user)

    run_enrollment.refresh_from_db()
    other_enrollment.refresh_from_db()
    program_enrollment.refresh_from_db()

    assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert run_enrollment.b2b_contract == contract
    # Left for the async task (or the retry job) to push into edX
    assert run_enrollment.edx_enrolled is False
    assert program_enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE
    assert program_enrollment.b2b_contract == contract

    assert other_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert other_enrollment.edx_enrolled is True

    mocked_edx_upgrade_push.assert_called_once_with([run_enrollment.id])


@pytest.mark.parametrize(
    "ineligibility",
    [
        "not_live",
        "deadline_passed",
        "no_verified_mode",
        "change_status",
        "inactive",
    ],
)
def test_attach_skips_ineligible_enrollments(
    mocked_edx_upgrade_push, django_capture_on_commit_callbacks, ineligibility
):
    """Enrollments that can't be upgraded are left alone on attach."""

    _, contract, run, program = _make_contract_with_courseware()
    user = UserFactory.create()
    enrollment_kwargs = {}

    if ineligibility == "not_live":
        run.live = False
        run.save()
        program.live = False
        program.save()
    elif ineligibility == "deadline_passed":
        run.upgrade_deadline = now_in_utc() - timedelta(days=1)
        run.save()
        # Programs don't have an upgrade deadline, so use another reason
        program.enrollment_modes.set(
            [EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)]
        )
    elif ineligibility == "no_verified_mode":
        audit_mode = EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
        run.enrollment_modes.set([audit_mode])
        program.enrollment_modes.set([audit_mode])
    elif ineligibility == "change_status":
        enrollment_kwargs["change_status"] = ENROLL_CHANGE_STATUS_DEFERRED
    else:
        enrollment_kwargs["active"] = False
        enrollment_kwargs["change_status"] = ENROLL_CHANGE_STATUS_UNENROLLED

    run_enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        edx_enrolled=True,
        **enrollment_kwargs,
    )
    program_enrollment = ProgramEnrollmentFactory.create(
        user=user,
        program=program,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        **enrollment_kwargs,
    )

    with django_capture_on_commit_callbacks(execute=True):
        user.b2b_contracts.add(contract)

    run_enrollment.refresh_from_db()
    program_enrollment.refresh_from_db()

    assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert run_enrollment.edx_enrolled is True
    assert run_enrollment.b2b_contract is None
    assert program_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    mocked_edx_upgrade_push.assert_not_called()


def test_attach_leaves_existing_memberships_alone(
    mocked_b2b_org_attach, mocked_edx_upgrade_push, django_capture_on_commit_callbacks
):
    """Re-adding a contract the user is already in doesn't upgrade anything."""

    org, contract, run, _ = _make_contract_with_courseware()
    user = UserFactory.create()
    user.b2b_contracts.add(contract)

    enrollment = CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )

    with django_capture_on_commit_callbacks(execute=True):
        org.add_user_contracts(user)

    enrollment.refresh_from_db()
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    mocked_edx_upgrade_push.assert_not_called()


def test_upgrade_enrollments_skips_edx_for_fake_runs(
    mocked_edx_upgrade_push, django_capture_on_commit_callbacks
):
    """Fake runs are upgraded locally but never pushed into edX."""

    _, contract, run, _ = _make_contract_with_courseware()
    run.run_tag = "fake-run"
    run.save()
    user = UserFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        edx_enrolled=True,
    )

    with django_capture_on_commit_callbacks(execute=True):
        upgraded_runs, upgraded_programs = upgrade_user_enrollments_for_contracts(
            user, [contract]
        )

    enrollment.refresh_from_db()
    assert upgraded_runs == [enrollment]
    assert upgraded_programs == []
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert enrollment.edx_enrolled is True
    mocked_edx_upgrade_push.assert_not_called()


def test_upgrade_enrollments_keeps_existing_contract(mocked_edx_upgrade_push):
    """An enrollment already tied to a contract keeps that contract."""

    _, contract, run, _ = _make_contract_with_courseware()
    other_contract = ContractPageFactory.create()
    run.b2b_contracts.add(other_contract)
    user = UserFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        b2b_contract=other_contract,
    )

    upgrade_user_enrollments_for_contracts(user, [contract])

    enrollment.refresh_from_db()
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert enrollment.b2b_contract == other_contract


def test_import_and_create_contract_run_forwards_filter_variants(mocker):
    """The variant filter reaches create_contract_run."""

    contract = ContractPageFactory.create()
    run = CourseRunFactory.create(is_source_run=True)
    mock_create_contract_run = mocker.patch("b2b.api.create_contract_run")
    filter_variants = list(contract.variant_options.all())

    import_and_create_contract_run(
        contract=contract,
        course_run_id=run.courseware_id,
        departments=[],
        filter_variants=filter_variants,
    )

    assert (
        mock_create_contract_run.call_args.kwargs["filter_variants"] == filter_variants
    )


def test_import_and_create_contract_run_empty_filter_imports_nothing(mocker):
    """An empty variant filter fails before the run is imported from edX."""

    contract = ContractPageFactory.create()
    mock_import = mocker.patch("courses.api.import_courserun_from_edx")

    with pytest.raises(SourceCourseIncompleteError):
        import_and_create_contract_run(
            contract=contract,
            course_run_id="course-v1:MITx+6.00x+2T2023",
            departments=[],
            filter_variants=[],
        )

    mock_import.assert_not_called()


@pytest.fixture
def public_contract_run():
    """A public run, priced at 100, that's also in a contract priced at 10."""

    contract = factories.ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
        enrollment_fixed_price=Decimal(10),
    )
    run = CourseRunFactory.create(b2b_only=False, b2b_contracts=[contract])
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=run, price=Decimal(100))

    return {"contract": contract, "run": run, "product": product}


def _basket_with(user, product, contract=None):
    """Make a basket for the user with the product in it."""

    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(
        basket=basket, product=product, quantity=1, b2b_contract=contract
    )
    return basket


@pytest.mark.parametrize("code_exists", [True, False])
def test_apply_contract_discounts_to_basket(public_contract_run, code_exists):
    """
    A contract member with a contract's run in the basket should get the
    contract's code, creating one if there isn't one, and the item should be
    tied to the contract.
    """

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    existing = (
        _attach_bulk_discount(contract, product, amount=Decimal(10))
        if code_exists
        else None
    )
    user = _make_contract_user({"c": contract}, ["c"])
    basket = _basket_with(user, product)

    updated = apply_contract_discounts_to_basket(basket)

    item = basket.basket_items.get()
    assert updated == [item]
    assert item.b2b_contract == contract
    discount = basket.discounts.get().redeemed_discount
    if code_exists:
        assert discount == existing
    assert discount.is_bulk
    assert discount.products.filter(product=product).exists()
    assert item.discounted_price == Decimal(10)

    # Running it again shouldn't change anything.
    assert apply_contract_discounts_to_basket(basket) == []
    assert basket.discounts.get().redeemed_discount == discount
    assert Discount.objects.filter(products__product=product).count() == 1


def test_apply_contract_discounts_to_basket_not_member(public_contract_run):
    """A learner who isn't in the contract pays the regular price."""

    basket = _basket_with(UserFactory.create(), public_contract_run["product"])

    assert apply_contract_discounts_to_basket(basket) == []
    assert basket.basket_items.get().b2b_contract is None
    assert not basket.discounts.exists()
    assert not Discount.objects.exists()


def test_apply_contract_discounts_to_basket_anonymous(public_contract_run):
    """Anonymous baskets get nothing."""

    basket = BasketFactory.create(user=None, anonymous_id=uuid4())
    BasketItem.objects.create(
        basket=basket, product=public_contract_run["product"], quantity=1
    )

    assert apply_contract_discounts_to_basket(basket) == []
    assert not basket.discounts.exists()


def test_apply_contract_discounts_to_basket_better_discount(public_contract_run):
    """If the basket already has a better deal, it's kept."""

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    user = _make_contract_user({"c": contract}, ["c"])
    basket = _basket_with(user, product)
    better = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_FIXED_PRICE, amount=Decimal(5)
    )
    BasketDiscount.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=user,
        redeemed_discount=better,
        redeemed_basket=basket,
    )

    assert apply_contract_discounts_to_basket(basket) == []
    assert basket.basket_items.get().b2b_contract is None
    assert basket.discounts.get().redeemed_discount == better


def test_apply_contract_discounts_to_basket_cheapest_contract(public_contract_run):
    """A learner in several contracts with the run gets the cheapest one."""

    contract = public_contract_run["contract"]
    run = public_contract_run["run"]
    product = public_contract_run["product"]
    cheaper = factories.ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
        enrollment_fixed_price=Decimal(3),
    )
    run.b2b_contracts.add(cheaper)
    cheaper_code = _attach_bulk_discount(cheaper, product, amount=Decimal(3))
    user = _make_contract_user({"c": contract, "d": cheaper}, ["c", "d"])
    basket = _basket_with(user, product)

    apply_contract_discounts_to_basket(basket)

    item = basket.basket_items.get()
    assert item.b2b_contract == cheaper
    assert basket.discounts.get().redeemed_discount == cheaper_code
    assert item.discounted_price == Decimal(3)


@pytest.mark.parametrize("user_in_contract", [True, False])
def test_apply_contract_discounts_to_basket_tied_item(
    public_contract_run, user_in_contract
):
    """
    An item already tied to a contract only gets that contract's code, and only
    if the learner is in it.
    """

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    user = UserFactory.create()
    if user_in_contract:
        user.b2b_contracts.add(contract)
    basket = _basket_with(user, product, contract)

    assert apply_contract_discounts_to_basket(basket) == []
    assert basket.basket_items.get().b2b_contract == contract
    assert basket.discounts.exists() is user_in_contract


@pytest.mark.parametrize("same_contract", [True, False])
def test_apply_discount_to_basket_keeps_contract_code(
    public_contract_run, same_contract
):
    """
    A cheaper code replaces the code of a contract an item is tied to only if
    it's for the same contract, so the basket stays valid for checkout.

    Contract codes are free in practice, so nothing undercuts one. This pins
    concrete behavior in case the scenario ever arises unintentionally; if
    that flow is ever intended, this behavior is subject to change.
    """

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    user = _make_contract_user({"c": contract}, ["c"])
    basket = _basket_with(user, product)
    apply_contract_discounts_to_basket(basket)
    contract_code = basket.discounts.get().redeemed_discount
    cheaper = (
        _attach_bulk_discount(contract, product, amount=Decimal(5))
        if same_contract
        else UnlimitedUseDiscountFactory.create(
            discount_type=DISCOUNT_TYPE_FIXED_PRICE, amount=Decimal(5)
        )
    )

    result = apply_discount_to_basket(basket, cheaper)

    assert result == (
        DiscountApplication.APPLIED
        if same_contract
        else DiscountApplication.CONTRACT_CODE_KEPT
    )
    assert basket.discounts.get().redeemed_discount == (
        cheaper if same_contract else contract_code
    )
    assert validate_basket_for_b2b_purchase(
        basket, get_active_contracts_from_basket_items(basket)
    )


def test_apply_user_discounts_applies_contract_code(public_contract_run):
    """The cart page's discount step should pick up contract pricing."""

    from ecommerce.api import apply_user_discounts  # noqa: PLC0415

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    user = _make_contract_user({"c": contract}, ["c"])
    basket = _basket_with(user, product)

    apply_user_discounts(basket)

    item = basket.basket_items.get()
    assert item.b2b_contract == contract
    assert item.discounted_price == Decimal(10)


def test_checkout_swaps_in_unused_contract_code(public_contract_run):
    """
    If the basket's one-time contract code was redeemed by someone else, checkout
    should swap in an unused code before checking the basket's discounts, rather
    than clearing the code and returning discount-invalid.
    """

    from ecommerce.api import generate_checkout_payload  # noqa: PLC0415

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]

    used_code, unused_code = [
        OneTimeDiscountFactory.create(
            is_bulk=True,
            discount_type=DISCOUNT_TYPE_FIXED_PRICE,
            amount=Decimal(0),
            b2b_contract=contract,
        )
        for _ in range(2)
    ]
    for code in (used_code, unused_code):
        DiscountProduct.objects.create(discount=code, product=product)

    user = _make_contract_user({"c": contract}, ["c"])
    basket = _basket_with(user, product, contract)
    BasketDiscount.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=user,
        redeemed_discount=used_code,
        redeemed_basket=basket,
    )

    # Someone else in the contract uses the code before this learner checks out.
    other_user = _make_contract_user({"c": contract}, ["c"])
    DiscountRedemption.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=other_user,
        redeemed_discount=used_code,
        redeemed_order=OrderFactory.create(
            purchaser=other_user, state=OrderStatus.FULFILLED
        ),
    )
    assert not used_code.is_redeemable_by(user, [product])

    result = generate_checkout_payload(_b2b_request(user), basket=basket)

    assert "error" not in result
    assert DiscountRedemption.objects.filter(
        redeemed_by=user, redeemed_discount=unused_code
    ).exists()
    assert not DiscountRedemption.objects.filter(
        redeemed_by=user, redeemed_discount=used_code
    ).exists()


@pytest.mark.parametrize("old_contract_state", ["expired", "inactive"])
def test_move_run_to_retirement_contract_removes_old_contract(old_contract_state):
    """Retirement removes old associations even when related managers hide them."""
    old_contract = ContractPageFactory.create(
        active=old_contract_state != "inactive",
        contract_end=(
            now_in_utc() - timedelta(days=1)
            if old_contract_state == "expired"
            else None
        ),
    )
    run = CourseRunFactory.create()
    run.b2b_contracts.add(old_contract)
    memberships = run.b2b_contracts.through.objects.filter(courserun_id=run.pk)

    assert memberships.filter(contractpage_id=old_contract.pk).exists()
    assert not run.b2b_contracts.filter(pk=old_contract.pk).exists()

    retirement_contract = move_run_to_retirement_contract(run)

    assert set(memberships.values_list("contractpage_id", flat=True)) == {
        retirement_contract.pk
    }


def test_add_user_org_membership_uses_the_membership_client(mocker, user):
    """Enrollment adds the member as the membership service account."""

    org = OrganizationPageFactory.create()
    bootstrap = mocker.patch("b2b.api.bootstrap_client")
    get_model = mocker.patch("b2b.api.get_keycloak_model")
    org_model = get_model.return_value

    assert add_user_org_membership(org, user) == org_model.associate.return_value

    bootstrap.assert_called_once_with(
        verify_realm=True, credentials=MEMBERSHIP_CREDENTIALS
    )
    assert get_model.call_args.kwargs["client"] is bootstrap.return_value
    org_model.associate.assert_called_once_with(
        "members", org.sso_organization_id, user.global_id
    )


def test_get_or_create_contract_discount_reserves_single_use_codes(public_contract_run):
    """
    Each learner handed a single-use code gets it reserved with a UserDiscount,
    so another learner can't be handed or redeem it first.
    """

    contract = public_contract_run["contract"]
    contract.max_learners = 5
    contract.save()
    product = public_contract_run["product"]
    code_a = _attach_bulk_discount(contract, product)
    code_b = _attach_bulk_discount(contract, product)
    for code in (code_a, code_b):
        code.redemption_type = REDEMPTION_TYPE_ONE_TIME
        code.save()
    user_a = _make_contract_user({"c": contract}, ["c"])
    user_b = _make_contract_user({"c": contract}, ["c"])

    assert _get_or_create_contract_discount(product, contract, user_a) == code_a
    # Asking again returns the same, reserved code; the next learner gets the next.
    assert _get_or_create_contract_discount(product, contract, user_a) == code_a
    assert _get_or_create_contract_discount(product, contract, user_b) == code_b

    assert list(code_a.user_discount_discount.values_list("user", flat=True)) == [
        user_a.id
    ]
    assert not code_a.is_redeemable_by(user_b)
    assert code_a.is_redeemable_by(user_a)

    # With every code reserved, a third learner gets a new one of their own.
    user_c = _make_contract_user({"c": contract}, ["c"])
    code_c = _get_or_create_contract_discount(product, contract, user_c)
    assert code_c not in (code_a, code_b)
    assert code_c.user_discount_discount.get().user == user_c


def test_get_or_create_contract_discount_does_not_reserve_unlimited_codes(
    public_contract_run,
):
    """An unlimited code is shared by the whole contract, so it has no allow list."""

    contract = public_contract_run["contract"]
    product = public_contract_run["product"]
    code = _attach_bulk_discount(contract, product)
    user = _make_contract_user({"c": contract}, ["c"])

    assert _get_or_create_contract_discount(product, contract, user) == code
    assert not UserDiscount.objects.filter(discount=code).exists()


def test_get_or_create_contract_discount_respects_attached_codes(public_contract_run):
    """
    A single-use code a learner attached with before codes were reserved is
    theirs: another learner isn't handed it, and the first learner gets it back.
    """

    contract = public_contract_run["contract"]
    contract.max_learners = 5
    contract.save()
    product = public_contract_run["product"]
    attached = _attach_bulk_discount(contract, product)
    other = _attach_bulk_discount(contract, product)
    for code in (attached, other):
        code.redemption_type = REDEMPTION_TYPE_ONE_TIME
        code.save()
    user_a = _make_contract_user({"c": contract}, ["c"])
    user_b = _make_contract_user({"c": contract}, ["c"])
    DiscountContractAttachmentRedemption.objects.create(
        discount=attached, contract=contract, user=user_a, redeemed_on=now_in_utc()
    )

    assert _get_or_create_contract_discount(product, contract, user_b) == other
    assert _get_or_create_contract_discount(product, contract, user_a) == attached
    assert attached.user_discount_discount.get().user == user_a


def test_get_or_create_contract_discount_skips_codes_pending_for_an_invitee(
    public_contract_run,
):
    """A code emailed to someone who hasn't joined yet isn't given to a member."""

    contract = public_contract_run["contract"]
    contract.max_learners = 5
    contract.save()
    product = public_contract_run["product"]
    invited = _attach_bulk_discount(contract, product)
    other = _attach_bulk_discount(contract, product)
    for code in (invited, other):
        code.redemption_type = REDEMPTION_TYPE_ONE_TIME
        code.save()
    member = _make_contract_user({"c": contract}, ["c"])
    DiscountContractAttachmentRedemption.objects.create(
        discount=invited, contract=contract, assigned_email="bob@example.com"
    )

    assert _get_or_create_contract_discount(product, contract, member) == other
    assert not invited.user_discount_discount.exists()


def test_get_or_create_contract_discount_skips_attached_code_reserved_for_another(
    public_contract_run,
):
    """A code two learners attached with, reserved for one, isn't given to the other."""

    contract = public_contract_run["contract"]
    contract.max_learners = 5
    contract.save()
    product = public_contract_run["product"]
    shared = _attach_bulk_discount(contract, product)
    shared.redemption_type = REDEMPTION_TYPE_ONE_TIME
    shared.save()
    user_a = _make_contract_user({"c": contract}, ["c"])
    user_b = _make_contract_user({"c": contract}, ["c"])
    for user in (user_a, user_b):
        DiscountContractAttachmentRedemption.objects.create(
            discount=shared, contract=contract, user=user, redeemed_on=now_in_utc()
        )
    UserDiscount.objects.create(discount=shared, user=user_a)

    assert _get_or_create_contract_discount(product, contract, user_b) != shared
    assert list(shared.user_discount_discount.values_list("user", flat=True)) == [
        user_a.id
    ]


def test_update_discount_to_unlimited_drops_reservations(public_contract_run):
    """Converting a reserved single-use code to unlimited makes it shared again."""

    contract = public_contract_run["contract"]
    contract.max_learners = 2
    contract.save()
    product = public_contract_run["product"]
    code = _attach_bulk_discount(contract, product)
    code.redemption_type = REDEMPTION_TYPE_ONE_TIME
    code.save()
    user = _make_contract_user({"c": contract}, ["c"])
    UserDiscount.objects.create(discount=code, user=user)

    contract.max_learners = None
    contract.save()
    ensure_enrollment_codes_exist(contract)

    code.refresh_from_db()
    assert code.redemption_type == REDEMPTION_TYPE_UNLIMITED
    assert not code.user_discount_discount.exists()
