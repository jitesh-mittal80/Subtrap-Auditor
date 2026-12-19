"""Three realistic demo payloads: a trap-laden HTML checkout, a roach-motel
gym contract, and a clean, ethical SaaS policy (the control sample)."""

SNEAKY_SAAS_HTML = """<!DOCTYPE html>
<html>
<head>
<title>StreamBoost Pro - Start Your Free Trial</title>
<style>
  body { font-family: Arial, sans-serif; color: #222222; background: #ffffff; }
  .hero h1 { font-size: 32px; }
  .btn-primary { background: #ff6a00; color: #ffffff; font-size: 20px; padding: 14px 28px; }
  .decline { font-size: 11px; color: #c8c8c8; }
  .fine-print { font-size: 9px; color: #bdbdbd; background: #ffffff; }
</style>
</head>
<body>
<div class="hero">
  <h1>Start your 7-day FREE trial of StreamBoost Pro</h1>
  <p>No commitment. Cancel anytime. Join 2 million happy creators.</p>
</div>

<form action="/checkout" method="post">
  <input type="hidden" name="auto_upgrade_to_annual" value="1">
  <input type="hidden" name="partner_data_sharing" value="opt_in">
  <input type="hidden" name="csrf_token" value="a81f3c">

  <fieldset>
    <legend>Customize your plan</legend>
    <label><input type="checkbox" name="premium_support" checked> Add Priority Support Plus for $14.99/month</label>
    <label><input type="checkbox" name="identity_shield" checked> Add Identity Shield for $9.99/month</label>
    <label><input type="checkbox" name="newsletter"> Send me occasional product tips</label>
  </fieldset>

  <button class="btn-primary" type="submit">Start My Free Trial</button>
  <p><a href="/skip" class="decline">No thanks, I don't want to save money and stay organized</a></p>

  <p class="fine-print">By clicking "Start My Free Trial" you authorize StreamBoost to charge your card $29.99 per month, increasing to $49.99 per month after the first 3 months, automatically every billing period until you cancel. Cancellation requests must be made by calling our support line Monday to Friday between 9am and 11am ET, at least 5 business days before your renewal date. Trial and add-on charges are non-refundable once billed.</p>

  <div style="display:none">Your account data, usage history and contact details may be shared with and sold to our marketing partners. Disputes are resolved exclusively by binding individual arbitration and you waive any right to participate in a class action.</div>
</form>
</body>
</html>
"""

GYM_ROACH_MOTEL_TEXT = """IRONPEAK FITNESS - MEMBERSHIP AGREEMENT TERMS

1. Membership Term and Renewal
Your membership begins on the Start Date and has an initial term of twelve (12) months. At the end of the initial term, your membership will automatically renew for successive twelve (12) month terms at the then-current rate, which IronPeak may increase at any time upon thirty (30) days' notice by posting to the member portal.

2. Fees
You agree to pay the monthly dues, the Annual Facilities Fee of $79.00 billed each June, and the Enhanced Club Maintenance Surcharge of up to $15.00 per month, which IronPeak may apply at its discretion. All fees are non-refundable.

3. Cancellation
Cancellation requests are only valid if delivered in writing by certified mail to the Home Club manager, and must be received at least sixty (60) days before your renewal date. Cancellation requests submitted by phone, email, through the app or website, or at the front desk will not be accepted. Members must also return their key fob in person to the Home Club during staffed hours, which may be limited. If you cancel during the initial term, you remain responsible for all remaining monthly dues through the end of the term.

4. Freezing Your Membership
A freeze may be requested only in person and requires a $10.00 monthly freeze fee. Freezing does not extend the notice requirements in Section 3.

5. Data and Privacy
IronPeak may share your personal information, including check-in history, biometric scan data and contact details, with affiliated companies and third-party marketing partners, and may sell such information for commercial purposes. You may opt out only by sending a written request by certified mail to our corporate office.

6. Dispute Resolution
YOU AGREE THAT ALL DISPUTES WILL BE RESOLVED SOLELY BY BINDING INDIVIDUAL ARBITRATION. YOU WAIVE YOUR RIGHT TO A JURY TRIAL AND TO PARTICIPATE IN ANY CLASS ACTION.
"""

CLEAN_ETHICAL_SAAS_TEXT = """PAPERTRAIL NOTES - SUBSCRIPTION & PRIVACY POLICY

1. Free Trial
Your 14-day free trial does not require a credit card. When the trial ends, your account moves to a free, read-only plan unless you choose to subscribe. We will never charge you automatically after a trial you started without payment details.

2. Pricing and Renewal
The Pro plan costs $8 per month or $80 per year, shown in full at checkout before you pay. Your subscription renews at the same price. We email you 7 days before every annual renewal and will give you at least 60 days' written notice before any price change takes effect.

3. How to Cancel
You can cancel at any time from Settings > Billing with two clicks, or by replying to any billing email. Cancellation takes effect immediately for future charges, and you keep access until the end of the period you have paid for.

4. Refunds
If you cancel within 30 days of a charge, including an annual renewal, we will refund that charge in full without asking questions. After 30 days we refund the unused portion of an annual plan on a pro-rata basis.

5. Optional Extras
Add-ons such as Extra Storage are never selected by default. Each is described with its price and must be switched on by you.

6. Your Data
We do not sell your personal data and we do not share it with advertisers. You can export or delete your data at any time from Settings > Privacy, and we complete deletion requests within 30 days.

7. Disputes
If we cannot resolve a complaint together, you may bring it in the courts of your home jurisdiction. We do not require arbitration and we do not restrict class actions.
"""

SAMPLES: dict[str, str] = {
    "Sneaky SaaS Free Trial HTML": SNEAKY_SAAS_HTML,
    "Gym Membership Roach Motel Terms": GYM_ROACH_MOTEL_TEXT,
    "Clean Ethical SaaS Policy": CLEAN_ETHICAL_SAAS_TEXT,
}
