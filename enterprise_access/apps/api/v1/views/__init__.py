"""
Top-level views module for convenience of maintaining
existing imports of browse and request AND access policy views.
"""
from .admin_portal_learner_profile import AdminLearnerProfileViewSet
from .bffs.checkout import CheckoutBFFViewSet
from .bffs.common import PingViewSet
from .bffs.learner_portal import LearnerPortalBFFViewSet
from .browse_and_request import (
    CouponCodeRequestViewSet,
    LearnerCreditRequestViewSet,
    LicenseRequestViewSet,
    SubsidyRequestCustomerConfigurationViewSet,
    SubsidyRequestViewSet
)
from .content_assignments.assignment_configuration import AssignmentConfigurationViewSet
from .content_assignments.assignments import LearnerContentAssignmentViewSet
from .content_assignments.assignments_admin import LearnerContentAssignmentAdminViewSet
from .customer_billing import (
    BillingManagementViewSet,
    CheckoutIntentViewSet,
    CustomerBillingViewSet,
    LearnerCreditTopUpViewSet,
    SspProductViewSet,
    StripeEventSummaryViewSet
)
from .pathways import CareerDiscoveryViewSet, PathwayViewSet
from .personalized_search import PersonalizedSearchTurnView
from .personalized_search_debug import PersonalizedSearchDebugConfigView
from .personalized_search_history import (
    PersonalizedSearchItemFeedbackView,
    PersonalizedSearchSessionDetailView,
    PersonalizedSearchSessionListView,
    PersonalizedSearchTurnFeedbackView
)
from .prompt import LearnerPathwaysViewSet
from .provisioning import ProvisioningCreateView, SubscriptionPlanOLIUpdateView
from .reseller_activations import UhcEventsView, UhcTokenView
from .subsidy_access_policy import (
    SubsidyAccessPolicyAllocateViewset,
    SubsidyAccessPolicyGroupViewset,
    SubsidyAccessPolicyRedeemViewset,
    SubsidyAccessPolicyTransactionsViewset,
    SubsidyAccessPolicyViewSet
)
from .testimonials import TestimonialViewSet
