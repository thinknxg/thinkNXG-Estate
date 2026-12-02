# Lease Renewal

A lease is renewed from the **Renew** button on the Lease Contract form, or from the Lease Contracts list in `/re-portal`. The 60-day ToDo now points staff to that button.

## What Renew does
- Opens a dialog: new start date (default: day after the old end), new end date (default: same duration), **rent increase** (Percent or fixed Amount per year; negative = decrease), deposit amount and *carry over held deposit*. A live preview shows previous vs new annual rent, contract value and deposit.
- Creates a **Draft** Lease Contract linked both ways (`renewed_from` / `renewed_to`), with the increase recorded (previous annual rent, % and amount). The old lease's open ToDo is closed and a comment is added.
- Submitting the draft generates the Rent Schedule and deposit as for any lease.

## Rules
- Eligible: submitted leases that are Active, Expiring or Expired and have no live renewal. One live renewal per lease.
- The renewal must start after the old end date; tenant, unit/property and company stay the same.
- Rent increase applies to annualised Rent charges; other charges keep their annual rate. All charges are re-based on the new term length.
- The old lease keeps running and invoicing until its end date. It becomes **Renewed** and the unit passes to the new lease when the renewal starts (daily pipeline, or immediately on submit if it starts today or earlier). If a gap exists the unit is Reserved.
- Deposit: carried over (re-pointed to the new lease) only when the new amount equals the held balance. Otherwise a new deposit is created and the old one is flagged for refund review.
- Cancelling or deleting the renewal releases the old lease (and returns a carried deposit).

## Not covered
Rent-cap / regulatory limits, mid-term rent revision, copying Ejari number and attachments. During the overlap window both leases show Active.
