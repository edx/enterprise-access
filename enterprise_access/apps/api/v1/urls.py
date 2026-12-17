""" API v1 URLs. """

from django.conf import settings
from django.urls import path
from rest_framework.routers import DefaultRouter

from enterprise_access.apps.api.v1 import views

app_name = 'v1'

router = DefaultRouter()

router.register("testimonials", views.TestimonialViewSet, "testimonials")
router.register('learner-pathways', views.LearnerPathwaysViewSet, 'learner-pathways')
router.register('learner-pathways', views.CareerDiscoveryViewSet, 'career-discovery')
router.register('learner-pathways', views.PathwayViewSet, 'pathway')
router.register("policy-redemption", views.SubsidyAccessPolicyRedeemViewset, 'policy-redemption')
router.register("policy-allocation", views.SubsidyAccessPolicyAllocateViewset, 'policy-allocation')
router.register("subsidy-access-policies", views.SubsidyAccessPolicyViewSet, 'subsidy-access-policies')
router.register("license-requests", views.LicenseRequestViewSet, 'license-requests')
router.register("coupon-code-requests", views.CouponCodeRequestViewSet, 'coupon-code-requests')
router.register('learner-credit-requests', views.LearnerCreditRequestViewSet, 'learner-credit-requests')
router.register("customer-configurations", views.SubsidyRequestCustomerConfigurationViewSet, 'customer-configurations')
router.register("assignment-configurations", views.AssignmentConfigurationViewSet, 'assignment-configurations')
router.register(
    r'assignment-configurations/(?P<assignment_configuration_uuid>[\S]+)/admin/assignments',
    views.LearnerContentAssignmentAdminViewSet,
    'admin-assignments',
)
router.register(
    r'assignment-configurations/(?P<assignment_configuration_uuid>[\S]+)/assignments',
    views.LearnerContentAssignmentViewSet,
    'assignments',
)
router.register(
    'admin-view',
    views.AdminLearnerProfileViewSet,
    'admin-view',
)
if settings.ENABLE_CUSTOMER_BILLING_API:
    router.register('customer-billing', views.CustomerBillingViewSet, 'customer-billing')
    router.register('ssp-products', views.SspProductViewSet, basename='ssp-products')
    router.register('checkout-intent', views.CheckoutIntentViewSet, basename='checkout-intent')
    router.register('stripe-event-summary', views.StripeEventSummaryViewSet, basename='stripe-event-summary')

# Always registered: the FEATURE_TOP_UP_LEARNER_CREDIT setting is checked per request (404 when off), not here.
router.register('learner-credit-top-ups', views.LearnerCreditTopUpViewSet, basename='learner-credit-top-ups')

if settings.ENABLE_BILLING_MANAGEMENT_API:
    router.register('billing-management', views.BillingManagementViewSet, basename='billing-management')


# BFFs
router.register('bffs/learner', views.LearnerPortalBFFViewSet, 'learner-portal-bff')
router.register('bffs/health', views.PingViewSet, 'bff-health')
if settings.ENABLE_CUSTOMER_BILLING_API:
    router.register('bffs/checkout', views.CheckoutBFFViewSet, 'checkout-bff')

# Other endpoints
urlpatterns = [
    path('personalized-search/turns/', views.PersonalizedSearchTurnView.as_view(), name='personalized-search-turns'),
    path('personalized-search/sessions/', views.PersonalizedSearchSessionListView.as_view(),
         name='personalized-search-sessions'),
    path('personalized-search/sessions/<uuid:session_uuid>/', views.PersonalizedSearchSessionDetailView.as_view(),
         name='personalized-search-session'),
    path('personalized-search/sessions/<uuid:session_uuid>/turns/<int:sequence>/feedback/',
         views.PersonalizedSearchTurnFeedbackView.as_view(), name='personalized-search-turn-feedback'),
    path('personalized-search/item-feedback/', views.PersonalizedSearchItemFeedbackView.as_view(),
         name='personalized-search-item-feedback'),
    path(
        'personalized-search/debug/',
        views.PersonalizedSearchDebugConfigView.as_view(),
        name='personalized-search-debug',
    ),
    path(
        'subsidy-access-policies/<uuid>/group-members',
        views.SubsidyAccessPolicyGroupViewset.as_view({'get': 'get_group_member_data_with_aggregates'}),
        name='aggregated-subsidy-enrollments'
    ),
    path(
        '<enterprise_uuid>/delete-group-association/<group_uuid>',
        views.SubsidyAccessPolicyGroupViewset.as_view({'delete': 'delete_policy_group_association'}),
        name='delete-group-association'
    ),
    path(
        'subsidy-access-policies/transactions/export/',
        views.SubsidyAccessPolicyTransactionsViewset.as_view({'get': 'export_transactions'}),
        name='transactions-export'
    ),
    path(
        'provisioning',
        views.ProvisioningCreateView.as_view(),
        name='provisioning-create',
    ),
    path('reseller/uhc/token/', views.UhcTokenView.as_view(), name='reseller-uhc-token'),
    path('reseller/uhc/events/', views.UhcEventsView.as_view(), name='reseller-uhc-events'),
    path(
        'provisioning/subscription-plan-oli-update',
        views.SubscriptionPlanOLIUpdateView.as_view(),
        name='subscription-plan-oli-update',
    ),
]

urlpatterns += router.urls
