"""
Serializers for the ``subsidy_requests`` app.
"""
import logging

from rest_framework import serializers

from enterprise_access.apps.content_assignments.models import LearnerContentAssignment
from enterprise_access.apps.subsidy_access_policy.models import SubsidyAccessPolicy
from enterprise_access.apps.subsidy_request.constants import SubsidyRequestStates
from enterprise_access.apps.subsidy_request.models import (
    CouponCodeRequest,
    LearnerCreditRequest,
    LearnerCreditRequestActions,
    LearnerCreditRequestConfiguration,
    LicenseRequest,
    SubsidyRequest,
    SubsidyRequestCustomerConfiguration
)
from enterprise_access.toggles import multi_plan_funding_enabled

logger = logging.getLogger(__name__)


class SubsidyRequestSerializer(serializers.ModelSerializer):
    """
    Serializer for the abstract `SubsidyRequest` model.
    """

    email = serializers.EmailField(read_only=True, source="user.email")
    lms_user_id = serializers.IntegerField(read_only=True, source="user.lms_user_id")
    reviewer_lms_user_id = serializers.IntegerField(read_only=True, source="reviewer.lms_user_id", allow_null=True)
    course_partners = serializers.JSONField(read_only=True)

    class Meta:
        model = SubsidyRequest
        fields = [
            'uuid',
            'user',
            'lms_user_id',
            'email',
            'course_id',
            'course_title',
            'course_partners',
            'enterprise_customer_uuid',
            'state',
            'reviewed_at',
            'reviewer_lms_user_id',
            'decline_reason',
            'created',
            'modified',
        ]
        read_only_fields = [
            'uuid',
            'state',
            'lms_user_id',
            'email',
            'course_title',
            'course_partners',
            'reviewed_at',
            'reviewer_lms_user_id',
            'created',
            'modified',
        ]
        extra_kwargs = {
            'user': {'write_only': True},
        }
        abstract = True


class LicenseRequestSerializer(SubsidyRequestSerializer):
    """
    Serializer for the `LicenseRequest` model.
    """

    class Meta:
        model = LicenseRequest
        fields = SubsidyRequestSerializer.Meta.fields + [
            'subscription_plan_uuid',
            'license_uuid'
        ]
        read_only_fields = SubsidyRequestSerializer.Meta.read_only_fields + [
            'subscription_plan_uuid',
            'license_uuid'
        ]
        extra_kwargs = SubsidyRequestSerializer.Meta.extra_kwargs


class CouponCodeRequestSerializer(SubsidyRequestSerializer):
    """
    Serializer for the `CouponCodeRequest` model.
    """

    course_id = serializers.CharField(
        allow_blank=False,
        required=True,
    )

    class Meta:
        model = CouponCodeRequest
        fields = SubsidyRequestSerializer.Meta.fields + [
            'coupon_id',
            'coupon_code'
        ]
        read_only_fields = SubsidyRequestSerializer.Meta.read_only_fields + [
            'coupon_id',
            'coupon_code'
        ]
        extra_kwargs = SubsidyRequestSerializer.Meta.extra_kwargs


class SubsidyRequestCustomerConfigurationSerializer(serializers.ModelSerializer):
    """
    Serializer for the `SubsidyRequestCustomerConfiguration` model.
    """
    changed_by_lms_user_id = serializers.IntegerField(read_only=True, source="changed_by.lms_user_id", allow_null=True)
    enable_multi_plan_funding = serializers.SerializerMethodField()

    class Meta:
        model = SubsidyRequestCustomerConfiguration
        fields = [
            'enterprise_customer_uuid',
            'subsidy_requests_enabled',
            'subsidy_type',
            'changed_by_lms_user_id',
            'enable_multi_plan_funding',
        ]

    def get_enable_multi_plan_funding(self, obj) -> bool:
        return multi_plan_funding_enabled() and obj.enable_multi_plan_funding

    def update(self, instance, validated_data):
        # Pop enterprise_customer_uuid so that it's read-only for updates.
        validated_data.pop('enterprise_customer_uuid', None)
        return super().update(instance, validated_data)


class LearnerCreditRequestConfigurationSerializer(serializers.ModelSerializer):
    """
    Serializer for the `LearnerCreditRequestConfiguration` model.
    """

    class Meta:
        model = LearnerCreditRequestConfiguration
        fields = "__all__"
        read_only_fields = ["uuid", "created", "modified"]


class LearnerCreditRequestSerializer(SubsidyRequestSerializer):
    """
    Serializer for the `LearnerCreditRequest` model.
    """

    learner_credit_request_config = serializers.PrimaryKeyRelatedField(
        queryset=LearnerCreditRequestConfiguration.objects.all(),
        required=False,
        allow_null=True,
    )
    assignment = serializers.PrimaryKeyRelatedField(
        queryset=LearnerContentAssignment.objects.all(),
        required=False,
        allow_null=True,
    )
    course_price = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Cost of the content in USD Cents.",
    )
    latest_action = serializers.SerializerMethodField()
    learner_request_state = serializers.CharField(
        read_only=True,
        help_text="Computed state based on action status and error conditions. "
                  "Returns 'waiting' for approved/reminded actions without errors, "
                  "'failed' for actions with error_reason, or the actual status otherwise"
    )

    class Meta:
        model = LearnerCreditRequest
        fields = SubsidyRequestSerializer.Meta.fields + [
            "learner_credit_request_config",
            "assignment",
            "course_price",
            "latest_action",
            "learner_request_state",
        ]
        read_only_fields = SubsidyRequestSerializer.Meta.read_only_fields + [
            "latest_action",
            "learner_request_state",
        ]
        extra_kwargs = SubsidyRequestSerializer.Meta.extra_kwargs

    def get_latest_action(self, obj):
        """
        Returns the latest action for this learner credit request, if any exists.
        """
        latest_action = obj.actions.order_by('-created').first()
        if latest_action:
            return LearnerCreditRequestActionsSerializer(latest_action).data
        return None


class LearnerCreditRequestActionsSerializer(serializers.ModelSerializer):
    """
    Serializer for the `LearnerCreditRequestActions` model.
    """

    class Meta:
        model = LearnerCreditRequestActions
        fields = [
            'uuid',
            'recent_action',
            'status',
            'error_reason',
            'traceback',
            'created',
            'modified',
            'learner_credit_request',
        ]
        read_only_fields = [
            'uuid',
            'created',
            'modified',
        ]
        extra_kwargs = {
            'learner_credit_request': {'write_only': True},
        }


class LearnerCreditRequestDeclineSerializer(serializers.Serializer):
    """
    Serializer for declining one or more learner credit requests.

    Accepts either ``subsidy_request_uuid`` (single UUID, legacy) or
    ``subsidy_request_uuids`` (list, mirrors the ``approve`` endpoint contract).
    Exactly one of the two MUST be provided.
    """

    subsidy_request_uuid = serializers.UUIDField(
        required=False, help_text="UUID of a single learner credit request to decline."
    )
    subsidy_request_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=False,
        help_text="List of LearnerCreditRequest UUIDs to decline.",
    )
    policy_uuid = serializers.UUIDField(
        required=False,
        help_text=(
            "The UUID of the SubsidyAccessPolicy associated with the requests. "
            "Optional; included for symmetry with the approve endpoint contract."
        ),
    )
    send_notification = serializers.BooleanField(
        default=False, help_text="Whether to send decline notification email to the learner"
    )
    disassociate_from_org = serializers.BooleanField(
        default=False, help_text="Whether to unlink the user from the enterprise organization"
    )
    decline_reason = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Reason for declining",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._learner_credit_requests = []

    def validate(self, attrs):
        single_uuid = attrs.get('subsidy_request_uuid')
        many_uuids = attrs.get('subsidy_request_uuids')

        if single_uuid and many_uuids:
            raise serializers.ValidationError(
                "Provide either subsidy_request_uuid or subsidy_request_uuids, not both."
            )
        if not single_uuid and not many_uuids:
            raise serializers.ValidationError(
                "Must provide subsidy_request_uuid or subsidy_request_uuids."
            )

        uuids = [single_uuid] if single_uuid else many_uuids

        learner_credit_requests = list(LearnerCreditRequest.objects.filter(uuid__in=uuids))
        found_uuids = {r.uuid for r in learner_credit_requests}
        missing = [str(u) for u in uuids if u not in found_uuids]
        if missing:
            raise serializers.ValidationError(
                f"Learner Credit Request(s) with UUID(s) {missing} not found."
            )

        non_declinable = [
            f'{r.uuid} (state: {r.state})' for r in learner_credit_requests
            if r.state != SubsidyRequestStates.REQUESTED
        ]
        if non_declinable:
            raise serializers.ValidationError(
                f"Learner Credit Request(s) cannot be declined: {non_declinable}"
            )

        self._learner_credit_requests = learner_credit_requests
        return attrs

    def get_learner_credit_request(self):
        """
        Legacy accessor; returns the single (or first) validated request.
        """
        return self._learner_credit_requests[0] if self._learner_credit_requests else None

    def get_learner_credit_requests(self):
        """
        Return all validated declinable LearnerCreditRequest objects.
        """
        return self._learner_credit_requests

    def create(self, validated_data):
        raise NotImplementedError("This serializer is for validation only")

    def update(self, instance, validated_data):
        raise NotImplementedError("This serializer is for validation only")


class LearnerCreditRequestApproveRequestSerializer(serializers.Serializer):
    """
    Request Serializer to validate subsidy-request ``approve`` endpoint POST data.

    For view: LearnerCreditRequestViewSet.approve
    """
    learner_credit_request_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
        help_text="A list of LearnerCreditRequest UUIDs to be approved."
    )
    policy_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the SubsidyAccessPolicy to use for this approval."
    )

    def create(self, validated_data):
        """
        Not implemented - this serializer is for validation only
        """
        raise NotImplementedError("This serializer is for validation only")

    def update(self, instance, validated_data):
        """
        Not implemented - this serializer is for validation only
        """
        raise NotImplementedError("This serializer is for validation only")


class LearnerCreditRequestApproveAllSerializer(serializers.Serializer):
    """
    Request serializer to validate the approve-all action.
    """
    policy_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the SubsidyAccessPolicy to use for this approval."
    )

    def create(self, validated_data):
        """
        Not implemented - this serializer is for validation only
        """
        raise NotImplementedError("This serializer is for validation only")

    def update(self, instance, validated_data):
        """
        Not implemented - this serializer is for validation only
        """
        raise NotImplementedError("This serializer is for validation only")


class LearnerCreditRequestApprovalResponseSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Response serializer shared by LearnerCreditRequestViewSet.approve and .approve_all.

    Guarantees a single, stable response contract across every return statement of both
    endpoints so callers don't branch on shape. Approved / failed UUIDs are split into
    two lists; ``error_message`` is only populated when the service itself failed
    (policy missing, lock contention, unhandled exception).
    """
    approved = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="UUIDs of requests that transitioned to APPROVED.",
    )
    failed = serializers.ListField(
        child=serializers.UUIDField(),
        help_text=(
            "UUIDs of requests that did not transition to APPROVED, whether because they "
            "were in a non-approvable state or were rejected by the policy."
        ),
    )
    error_message = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text="Human-readable summary of a service-level failure, if any.",
    )


class LearnerCreditRequestDeclineAllSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Request serializer to validate the decline-all action.
    """
    policy_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the SubsidyAccessPolicy to filter requests by."
    )
    decline_reason = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Reason for declining all matching requests.",
    )


# pylint: disable=abstract-method
class LearnerCreditRequestCancelSerializer(serializers.Serializer):
    """
    Request serializer to validate cancel endpoint query params.

    For view: LearnerCreditRequestViewSet.cancel
    """
    request_uuid = serializers.UUIDField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._learner_credit_request = None

    def validate_request_uuid(self, value):
        """
        Validate that the learner credit request exists and store it for later use.
        """
        try:
            learner_credit_request = LearnerCreditRequest.objects.get(uuid=value)
            self._learner_credit_request = learner_credit_request
            return value
        except LearnerCreditRequest.DoesNotExist as exc:
            raise serializers.ValidationError(f"Learner credit request with uuid {value} not found.") from exc

    def get_learner_credit_request(self):
        """
        Return the already-fetched learner credit request object.
        """
        return getattr(self, '_learner_credit_request', None)


class LearnerCreditRequestCancelAllSerializer(serializers.Serializer):
    """
    Request serializer to validate cancel-all endpoint for LearnerCreditRequests.

    For view: LearnerCreditRequestViewSet.cancel_all
    """
    enterprise_customer_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the enterprise customer."
    )
    policy_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the SubsidyAccessPolicy to filter requests."
    )
    learner_request_state = serializers.CharField(
        required=False,
        help_text="Optional learner request state to filter by."
    )

    def validate(self, attrs):
        """
        Validate that the enterprise customer UUID matches the policy's enterprise.
        Returns attrs silently if validation fails - view will return generic 404 to prevent enumeration.
        """
        policy_uuid = attrs['policy_uuid']
        enterprise_customer_uuid = attrs['enterprise_customer_uuid']

        try:
            policy = SubsidyAccessPolicy.objects.get(uuid=policy_uuid)
            if str(policy.enterprise_customer_uuid) != str(enterprise_customer_uuid):
                # Don't reveal mismatch - let view return generic 404
                attrs['_validation_failed'] = True
        except SubsidyAccessPolicy.DoesNotExist:
            # Don't reveal policy doesn't exist - let view return generic 404
            attrs['_validation_failed'] = True

        return attrs


class LearnerCreditRequestBulkCancelSerializer(serializers.Serializer):
    """
    Request serializer to validate bulk cancel endpoint for LearnerCreditRequests.

    For view: LearnerCreditRequestViewSet.bulk_cancel
    """
    learner_credit_request_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
        help_text="A list of LearnerCreditRequest UUIDs to be cancelled."
    )
    enterprise_customer_uuid = serializers.UUIDField(
        required=True,
        help_text="The enterprise customer UUID for permission validation."
    )


class LearnerCreditRequestRemindSerializer(serializers.Serializer):
    """
    Request serializer to validate remind endpoint for LearnerCreditRequests.

    For view: LearnerCreditRequestViewSet.remind
    """
    learner_credit_request_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
        help_text="A list of LearnerCreditRequest UUIDs to be reminded."
    )


class LearnerCreditRequestRemindAllSerializer(serializers.Serializer):
    """
    Request serializer to validate remind-all endpoint for LearnerCreditRequests.

    For view: LearnerCreditRequestViewSet.remind_all
    """
    policy_uuid = serializers.UUIDField(
        required=True,
        help_text="The UUID of the SubsidyAccessPolicy to filter requests."
    )
    learner_request_state = serializers.CharField(
        required=False,
        help_text="Optional learner request state to filter by."
    )
