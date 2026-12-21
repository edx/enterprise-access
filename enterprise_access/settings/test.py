import os
import tempfile

from enterprise_access.settings.base import *

INSTALLED_APPS += (
    'enterprise_access.apps.workflow.tests',
    'enterprise_access.apps.pathways.tests',
)

# IN-MEMORY TEST DATABASE
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
        'USER': '',
        'PASSWORD': '',
        'HOST': '',
        'PORT': '',
    },
}
# END IN-MEMORY TEST DATABASE

# BEGIN CELERY
CELERY_BROKER_URL = "memory://"
CELERY_TASK_ALWAYS_EAGER = True
results_dir = tempfile.TemporaryDirectory()
CELERY_RESULT_BACKEND = f'file://{results_dir.name}'
# END CELERY

# A faster (but less secure) password hasher like MD5 makes UserFactory faster, shaving ~80% off
# test runtimes compared with the more secure PBKDF2-based hasher used in production.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

ECOMMERCE_URL = 'http://ecommerce.example.com'
LICENSE_MANAGER_URL = 'http://license-manager.example.com'
LMS_URL = 'http://edx-platform.example.com'
ENTERPRISE_LEARNER_PORTAL_URL = 'http://enterprise-learner-portal.example.com'
ENTERPRISE_ADMIN_PORTAL_URL = 'http://enterprise-admin-portal.example.com'
DISCOVERY_URL = 'http://discovery.example.com'
ENTERPRISE_CATALOG_URL = 'http://enterprise-catalog.example.com'
ENTERPRISE_SUBSIDY_URL = 'http://enterprise-subsidy.example.com'
ENTERPRISE_ACCESS_URL = 'http://enterprise-access.example.com'

BRAZE_APPROVE_NOTIFICATION_CAMPAIGN = 'test-approve-campaign'
BRAZE_DECLINE_NOTIFICATION_CAMPAIGN = 'test-decline-campaign'
BRAZE_AUTO_DECLINE_NOTIFICATION_CAMPAIGN = 'test-campaign-id'
BRAZE_NEW_REQUESTS_NOTIFICATION_CAMPAIGN = 'test-new-subsidy-campaign'
BRAZE_ASSIGNMENT_REMINDER_NOTIFICATION_CAMPAIGN = 'test-assignment-remind-campaign'
BRAZE_ASSIGNMENT_REMINDER_POST_LOGISTRATION_NOTIFICATION_CAMPAIGN = 'test-assignment-remind-post-logistration-campaign'
BRAZE_ASSIGNMENT_CANCELLED_NOTIFICATION_CAMPAIGN = 'test-assignment-cancelled-campaign'
BRAZE_ASSIGNMENT_NOTIFICATION_CAMPAIGN = 'test-assignment-notification-campaign'
BRAZE_ASSIGNMENT_AUTOMATIC_CANCELLATION_NOTIFICATION_CAMPAIGN = 'test-assignment-expired-campaign'
BRAZE_LEARNER_CREDIT_BNR_AUTOMATIC_EXPIRATION_NOTIFICATION_CAMPAIGN = 'test-bnr-expired-campaign'
BRAZE_GROUPS_EMAIL_AUTO_REMINDER_DAY_5_CAMPAIGN = 'test-day-5-reminder-campaign'
BRAZE_GROUPS_EMAIL_AUTO_REMINDER_DAY_25_CAMPAIGN = 'test-day-25-reminder-campaign'
BRAZE_GROUPS_EMAIL_AUTO_REMINDER_DAY_50_CAMPAIGN = 'test-day-50-reminder-campaign'
BRAZE_GROUPS_EMAIL_AUTO_REMINDER_DAY_65_CAMPAIGN = 'test-day-65-reminder-campaign'
BRAZE_GROUPS_EMAIL_AUTO_REMINDER_DAY_85_CAMPAIGN = 'test-day-85-reminder-campaign'
BRAZE_TRIAL_CANCELLATION_CAMPAIGN = 'test-trial-cancellation-campaign'
BRAZE_PAID_CANCELLATION_CAMPAIGN = 'test-paid-cancellation-campaign'
BRAZE_ENTERPRISE_PROVISION_TRIAL_ENDING_SOON_CAMPAIGN = 'test-trial-ending-reminder-campaign'
# Enterprise provision campaigns (test defaults)
BRAZE_ENTERPRISE_PROVISION_SIGNUP_CONFIRMATION_CAMPAIGN = 'test-enterprise-signup-confirmation-campaign'
BRAZE_ENTERPRISE_PROVISION_PAYMENT_RECEIPT_CAMPAIGN = 'test-enterprise-payment-receipt-campaign'
BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN = 'test-trial-end-subscription-started-campaign'
BRAZE_BILLING_ERROR_CAMPAIGN = 'test-billing-error-campaign'
BRAZE_ENTERPRISE_SSP_TRIAL_SUBSCRIPTION_REINSTATED_CAMPAIGN = 'test-trial-subscription-reinstated-campaign'
BRAZE_ENTERPRISE_SSP_PAID_SUBSCRIPTION_REINSTATED_CAMPAIGN = 'test-paid-subscription-reinstated-campaign'
BRAZE_ENTERPRISE_PROVISION_TRIAL_END_SUBSCRIPTION_ENDED_CAMPAIGN = 'test-trial-ended-cancellation-campaign'
BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_ENDED_AND_CANCELLED_CAMPAIGN = 'test-subscription-ended-cancelled-campaign'
BRAZE_ENTERPRISE_PROVISION_SUBSCRIPTION_RENEWAL_NOTICE_CAMPAIGN = 'test-subscription-renewal-notice-campaign'
BRAZE_SSP_RENEWAL_REMINDER_40_DAY_CAMPAIGN_UUID = 'test-renewal-reminder-40-day-campaign'
BRAZE_SSP_RENEWAL_REMINDER_72_HOUR_CAMPAIGN_UUID = 'test-renewal-reminder-72-hour-campaign'
BRAZE_SSP_RENEWAL_CANCELLATION_CONFIRMATION_CAMPAIGN_UUID = 'test-renewal-cancellation-confirmation-campaign'
BRAZE_SSP_RENEWAL_FAILED_PAYMENT_CAMPAIGN_UUID = 'test-renewal-failed-payment-campaign'
BRAZE_SSP_RENEWAL_RECEIPT_CAMPAIGN_UUID = 'test-renewal-receipt-campaign'
BRAZE_SSP_RENEWAL_REINSTATEMENT_CAMPAIGN_UUID = 'test-renewal-reinstatement-campaign'

# ============================================================
# SSP Essentials Braze Campaign Settings (Test)
# ============================================================
BRAZE_ESSENTIALS_SIGNUP_CONFIRMATION_CAMPAIGN = 'test-essentials-signup-confirmation-uuid'
BRAZE_ESSENTIALS_TRIAL_ENDING_SOON_CAMPAIGN = 'test-essentials-trial-ending-soon-uuid'
BRAZE_ESSENTIALS_TRIAL_CANCELLATION_CAMPAIGN = 'test-essentials-trial-cancellation-uuid'
BRAZE_ESSENTIALS_PAYMENT_RECEIPT_CAMPAIGN = 'test-essentials-payment-receipt-uuid'
BRAZE_ESSENTIALS_TRIAL_END_SUBSCRIPTION_STARTED_CAMPAIGN = 'test-essentials-trial-end-sub-started-uuid'
BRAZE_ESSENTIALS_BILLING_ERROR_CAMPAIGN = 'test-essentials-billing-error-uuid'
BRAZE_ESSENTIALS_PAID_CANCELLATION_CAMPAIGN = 'test-essentials-paid-cancellation-uuid'

################### Kafka Related Settings ##############################
KAFKA_ENABLED = False

KAFKA_BOOTSTRAP_SERVER = 'edx.devstack.kafka:29092'
SCHEMA_REGISTRY_URL = 'http://edx.devstack.schema-registry:8081'
KAFKA_REPLICATION_FACTOR_PER_TOPIC = 1

COUPON_CODE_REQUEST_TOPIC_NAME = "coupon-code-request-test"
LICENSE_REQUEST_TOPIC_NAME = "license-request-test"
ACCESS_POLICY_TOPIC_NAME = "access-policy-test"
SUBSIDY_REDEMPTION_TOPIC_NAME = "subsidy-redemption-test"
KAFKA_TOPICS = [
    COUPON_CODE_REQUEST_TOPIC_NAME,
    LICENSE_REQUEST_TOPIC_NAME,

    # Access policy events
    ACCESS_POLICY_TOPIC_NAME,
    SUBSIDY_REDEMPTION_TOPIC_NAME,
]
################### End Kafka Related Settings ##############################

### SSP Tests ###
SSP_PRODUCT_BACKFILL_DATA = [
    {
        'slug': 'teams-yearly',
        'stripe_price_lookup_key': 'teams_subscription_license_yearly',
        'academy_uuid': None,
        'catalog_query_uuid': 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
        'license_manager_product_id_trial': 2,
        'license_manager_product_id_paid': 1,
        'is_active': True,
        'marketing_url': 'https://example.com/teams',
    }
]
ENABLE_CUSTOMER_BILLING_API = True
ENABLE_BILLING_MANAGEMENT_API = True

ENABLE_STRIPE_EVENT_SUMMARIES = True
### End SSP Tests ###
