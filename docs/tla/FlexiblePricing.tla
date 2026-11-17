---------------------------- MODULE FlexiblePricing ----------------------------
(***************************************************************************)
(* Flexible (financial-aid) pricing for one learner and one course/program. *)
(*                                                                         *)
(* Code facts (flexiblepricing/*, cms/models.py FlexiblePricingRequestForm):*)
(*  - A learner has at most one FlexiblePrice per courseware object. A form *)
(*    submission picks the CURRENT tier for the learner's income; a tier    *)
(*    with a zero discount, or income above the country threshold,          *)
(*    auto-approves; otherwise the request waits for manual approval.       *)
(*    A reset request may be resubmitted and is re-used.                    *)
(*  - Staff change the status through the API / admin (any status).         *)
(*  - The discount applies at pricing time only if the status is approved/  *)
(*    auto-approved AND tier.current (determine_courseware_flexible_price_  *)
(*    discount, is_courseware_flexible_price_approved).                     *)
(*  - post_save on FlexiblePrice with an approved/auto-approved status      *)
(*    queues process_flexible_price_discount_task, which POSTs a NEW        *)
(*    "financial-assistance" discount to the unified-ecommerce service for  *)
(*    every enrollable run. Nothing revokes it when the request is denied   *)
(*    or reset.                                                             *)
(*  Out of scope: discount dates, multi-run products, income amounts.       *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS CanRetireTier, MaxExt

Tiers == {"t0", "t1", "t2"}
Disc  == [t \in Tiers |-> IF t = "t0" THEN 0 ELSE 1]       \* t0: no discount

VARIABLES
    status,   \* "none" | "pending" | "approved" | "auto" | "denied" | "reset"
    tier,     \* tier on the request, or "none"
    cur,      \* [Tiers -> BOOLEAN]  FlexiblePriceTier.current
    ext       \* discounts created in the external service (saturating)

vars == <<status, tier, cur, ext>>

Init ==
    /\ status = "none" /\ tier = "none"
    /\ cur = [t \in Tiers |-> t # "t2"]     \* t0 and t1 are current, t2 is the replacement
    /\ ext = 0

Approved == status \in {"approved", "auto"}

\* The save-signal: an approved/auto-approved save queues the task, which POSTs a
\* new external discount when the tier is current and its amount is non-zero.
Saved(s, t) ==
    ext' = IF s \in {"approved", "auto"} /\ t # "none" /\ cur[t] /\ Disc[t] > 0
             THEN IF ext < MaxExt THEN ext + 1 ELSE ext
             ELSE ext

\* Form submission, either first time or after a reset.
Submit(t, autoOk) ==
    /\ status \in {"none", "reset"}
    /\ cur[t]
    /\ LET s == IF Disc[t] = 0 \/ autoOk THEN "auto" ELSE "pending"
       IN /\ status' = s /\ Saved(s, t)
    /\ tier' = t /\ UNCHANGED cur

\* Staff set a status (API PATCH / admin).
StaffSet(s) ==
    /\ status # "none" /\ s \in {"pending", "approved", "denied", "reset"} /\ s # status
    /\ status' = s /\ Saved(s, tier) /\ UNCHANGED <<tier, cur>>

\* Any other save of an approved request (e.g. an admin edits the justification).
EditSave ==
    /\ status # "none" /\ Saved(status, tier)
    /\ UNCHANGED <<status, tier, cur>>

\* Admin replaces a tier: the old one stops being current, the new one starts.
RetireTier ==
    /\ CanRetireTier /\ cur["t1"] /\ ~cur["t2"]
    /\ cur' = [cur EXCEPT !["t1"] = FALSE, !["t2"] = TRUE]
    /\ UNCHANGED <<status, tier, ext>>

Next ==
    \/ \E t \in Tiers, b \in BOOLEAN : Submit(t, b)
    \/ \E s \in {"pending", "approved", "denied", "reset"} : StaffSet(s)
    \/ EditSave \/ RetireTier

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ status \in {"none", "pending", "approved", "auto", "denied", "reset"}
    /\ tier \in Tiers \cup {"none"} /\ cur \in [Tiers -> BOOLEAN] /\ ext \in 0..MaxExt

\* The learner receives the discount at checkout.
GetsDiscount == Approved /\ tier # "none" /\ cur[tier] /\ Disc[tier] > 0

\* F1: an approved request with a real discount actually gives the learner it.
InvApprovedGetsDiscount == (Approved /\ tier # "none" /\ Disc[tier] > 0) => GetsDiscount

\* F2: at most one external discount exists per request.
InvOneExternalDiscount == ext <= 1

\* F3: an external discount exists only while the request is approved.
InvExternalMatchesStatus == ext > 0 => Approved

\* F4: a denied or reset request never leaves a usable discount behind
\* (action form: the step that denies/resets must not leave ext > 0).
ActDenyClearsDiscount ==
    [][(status' \in {"denied", "reset"}) => ext' = 0]_vars
=============================================================================
