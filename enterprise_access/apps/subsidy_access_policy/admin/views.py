"""
Custom Django Admin views for subsidy_access_policy app.
"""
import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import View

from enterprise_access.apps.subsidy_access_policy import constants
from enterprise_access.apps.subsidy_access_policy.admin.forms import (
    DepositFundsForm,
    LateRedemptionDaysFromNowChoices,
    SetLateRedemptionForm
)
from enterprise_access.apps.subsidy_access_policy.admin.utils import UrlNames
from enterprise_access.apps.subsidy_access_policy.models import SubsidyAccessPolicy
from enterprise_access.utils import localized_utcnow

logger = logging.getLogger(__name__)


class SubsidyAccessPolicySetLateRedemptionView(View):
    """
    View which allows admins to set the late redemption timeline for a given policy.
    """
    template = "subsidy_access_policy/admin/set_late_redemption.html"

    def get(self, request, policy_uuid):
        """
        Handle GET request - render "Set Late Redemption" form.

        Args:
            request (django.http.request.HttpRequest): Request instance
            policy_uuid (str): Subsidy Access Policy UUID

        Returns:
            django.http.response.HttpResponse: HttpResponse
        """
        policy = SubsidyAccessPolicy.objects.get(uuid=policy_uuid)
        opts = policy._meta
        context = {
            'ENTERPRISE_LEARNER_PORTAL_URL': settings.ENTERPRISE_LEARNER_PORTAL_URL,
            'set_late_redemption_form': SetLateRedemptionForm(),
            'subsidy_access_policy': policy,
            'opts': opts,
        }
        return render(request, self.template, context)

    def post(self, request, policy_uuid):
        """
        Handle POST request - handle form submissions.

        Arguments:
            request (django.http.request.HttpRequest): Request instance
            policy_uuid (str): Subsidy Access Policy UUID

        Returns:
            django.http.response.HttpResponse: HttpResponse
        """
        policy = SubsidyAccessPolicy.objects.get(uuid=policy_uuid)
        set_late_redemption_form = SetLateRedemptionForm(request.POST)

        if set_late_redemption_form.is_valid():
            days_from_now = set_late_redemption_form.cleaned_data.get('days_from_now')
            if days_from_now == LateRedemptionDaysFromNowChoices.DISABLE_NOW:
                policy.late_redemption_allowed_until = None
                policy.save()
            else:
                late_redemption_allowed_until = localized_utcnow() + timedelta(days=int(days_from_now))
                # Force time to the end-of-day UTC. This is consistent with the help text in the HTML template.
                late_redemption_allowed_until = late_redemption_allowed_until.replace(
                    hour=23,
                    minute=59,
                    second=59,
                    microsecond=999999,
                )
                policy.late_redemption_allowed_until = late_redemption_allowed_until
                policy.save()

            messages.success(request, _("Successfully set late redemption."))

            # Redirect to form GET if everything went smooth.
            set_late_redemption_url = reverse("admin:" + UrlNames.SET_LATE_REDEMPTION, args=(policy_uuid,))
            return HttpResponseRedirect(set_late_redemption_url)

        # Somehow, form validation failed. Re-render form.
        context = {
            'set_late_redemption_form': SetLateRedemptionForm(),
            'subsidy_access_policy': policy,
            'ENTERPRISE_LEARNER_PORTAL_URL': settings.ENTERPRISE_LEARNER_PORTAL_URL
        }
        return render(request, self.template, context)


class SubsidyAccessPolicyDepositFundsView(View):
    """
    View which allows admins to deposit funds into a Subsidy from a Policy.
    """
    template = "subsidy_access_policy/admin/deposit_funds.html"

    def get(self, request, policy_uuid):
        """
        Handle GET request - render "Deposit Funds" form.

        Args:
            request (django.http.request.HttpRequest): Request instance
            policy_uuid (str): Subsidy Access Policy UUID

        Returns:
            django.http.response.HttpResponse: HttpResponse
        """
        policy = SubsidyAccessPolicy.objects.get(uuid=policy_uuid)
        opts = policy._meta
        context = {
            'deposit_funds_form': DepositFundsForm(),
            'subsidy_access_policy': policy,
            'opts': opts,
        }
        return render(request, self.template, context)

    def post(self, request, policy_uuid):
        """
        Handle POST request - handle form submissions.

        Arguments:
            request (django.http.request.HttpRequest): Request instance
            policy_uuid (str): Subsidy Access Policy UUID

        Returns:
            django.http.response.HttpResponse: HttpResponse
        """
        policy = SubsidyAccessPolicy.objects.get(uuid=policy_uuid)
        opts = policy._meta
        deposit_funds_form = DepositFundsForm(request.POST)
        deposit_funds_url = reverse("admin:" + UrlNames.DEPOSIT_FUNDS, args=(policy_uuid,))

        if deposit_funds_form.is_valid():
            desired_deposit_quantity_usd = deposit_funds_form.cleaned_data.get('desired_quantity_usd')
            sales_contract_reference_id = deposit_funds_form.cleaned_data.get('sales_contract_reference_id')

            try:
                policy.create_deposit(
                    desired_deposit_quantity=desired_deposit_quantity_usd * constants.CENTS_PER_DOLLAR,
                    sales_contract_reference_id=sales_contract_reference_id,
                    sales_contract_reference_provider=settings.SALES_CONTRACT_REFERENCE_PROVIDER_SLUG,
                )
            except (ValidationError, requests.exceptions.RequestException) as exc:
                # Only a SubsidyAPIHTTPError from the deposit request has an error_response.
                error_response = getattr(exc, 'error_response', None)
                if error_response is None or error_response.status_code >= 500:
                    # 5xx, no response, or a failed raise: the deposit may exist. Redirect, as after a deposit: a
                    # filled-in form, or a refresh that reposts it, would deposit again under a new key.
                    logger.exception('Deposit for policy %s may have been made; spend_limit not raised.', policy_uuid)
                    messages.error(request, _(
                        "The deposit of ${amount:,.2f} under {reference_id} may have been made, but this policy's "
                        "spend limit was not changed. Check the subsidy's ledger: if the deposit is there, raise the "
                        "spend limit by hand instead of depositing again."
                    ).format(amount=desired_deposit_quantity_usd, reference_id=sales_contract_reference_id))
                    return HttpResponseRedirect(deposit_funds_url)
                # enterprise-subsidy refused the deposit (a 4xx), and create_deposit() logged it.
                messages.error(request, _(
                    "The deposit failed: enterprise-subsidy returned HTTP {status_code}. This policy's spend "
                    "limit was not changed. Check the subsidy's ledger before trying again."
                ).format(status_code=error_response.status_code))
            else:
                messages.success(request, _("Successfully deposited funds."))

                # Redirect to form GET if everything went smooth.
                return HttpResponseRedirect(deposit_funds_url)
        else:
            messages.error(request, _("One or more invalid inputs."))

        # Form validation failed, or enterprise-subsidy refused the deposit. Re-render the form with what was entered.
        context = {
            'deposit_funds_form': deposit_funds_form,
            'subsidy_access_policy': policy,
            'opts': opts,
        }
        return render(request, self.template, context)
