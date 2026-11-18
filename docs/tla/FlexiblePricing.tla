---------------------------- MODULE FlexiblePricing ----------------------------
(***************************************************************************)
(* Flexible (financial-aid) pricing for one learner.                       *)
(*                                                                         *)
(* Code facts (flexiblepricing/*, cms/models.py FlexiblePricingRequestForm,*)
(* ecommerce/api.py):                                                      *)
(*  - A learner has at most one FlexiblePrice per courseware object. A form *)
(*    submission picks the CURRENT tier for the learner's income; a tier    *)
(*    with a zero discount, or income above the country threshold,          *)
(*    auto-approves; otherwise the request waits for manual approval.       *)
(*    A reset request may be resubmitted and is re-used. The country used   *)
(*    is country_of_income stored on the request; nothing re-reads the      *)
(*    user's country later.                                                 *)
(*  - Staff change the status through the API / admin (any status).         *)
(*  - The discount applies at pricing time only if the status is approved/  *)
(*    auto-approved AND tier.current (determine_courseware_flexible_price_  *)
(*    discount, is_courseware_flexible_price_approved). For a course run it *)
(*    checks the course's request first, then the program's.                *)
(*  - post_save on FlexiblePrice with an approved/auto-approved status      *)
(*    queues process_flexible_price_discount_task, which POSTs a NEW        *)
(*    "financial-assistance" discount to the unified-ecommerce service for  *)
(*    every ENROLLABLE run that exists at that moment (a program request    *)
(*    loops over all of the program's courses). Nothing revokes it when the *)
(*    request is denied or reset, and nothing creates one for a run that    *)
(*    appears later.                                                        *)
(*  - _apply_user_discounts_to_basket (called on every basket view and at   *)
(*    checkout preflight) drops its own financial-assistance BasketDiscount,*)
(*    then returns without applying anything if ANY other BasketDiscount    *)
(*    exists; otherwise it prices the basket from the FIRST item only.      *)
(*    apply_discount_to_basket (typed codes, contract codes) replaces the   *)
(*    applied discount when the new one is at or below its price, and it    *)
(*    refuses financial-assistance discounts (allow_finaid is False).       *)
(*    Its docstring says the cheapest applicable discount wins whatever     *)
(*    order candidates arrive in. One BasketDiscount per basket, so         *)
(*    discounts never stack.                                                *)
(*  Out of scope: discount dates, income amounts, currencies.               *)
(*                                                                         *)
(* Switches (all FALSE reproduces the original model):                     *)
(*  CanRetireTier  an admin replaces tier t1 by t2                         *)
(*  CanAddRun      a new enrollable run of course X appears later          *)
(*  HasProgramReq  a program-level request over courses X and Y            *)
(*  HasBasket      model the basket: typed code vs. financial assistance   *)
(*  MultiItem      the basket holds two items, order unspecified           *)
(* Not modeled: a change of the learner's country (the code never re-reads  *)
(* it, so there is no rule to check); contract discounts are an instance of *)
(* "a typed code" in the basket model (same replace-if-not-worse path).     *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS CanRetireTier, MaxExt, CanAddRun, HasProgramReq, HasBasket, MultiItem

Tiers == {"t0", "t1", "t2"}
Disc  == [t \in Tiers |-> IF t = "t0" THEN 0 ELSE 1]       \* t0: no discount
Crs   == [r \in {1, 2, 3} |-> IF r = 2 THEN "Y" ELSE "X"]  \* run -> course; runs 1, 3 of X

VARIABLES
    status,   \* "none" | "pending" | "approved" | "auto" | "denied" | "reset"
    tier,     \* tier on the request, or "none"
    cur,      \* [Tiers -> BOOLEAN]  FlexiblePriceTier.current
    ext,      \* discounts created in the external service by the course request (saturating)
    live,     \* enrollable runs
    cov,      \* runs that have an external discount for the learner
    pst, ptier, extP,   \* program-level request: status, tier, external discounts
    bd,       \* the basket's discount: "none" | "fa" | "code"
    codeOn,   \* the learner has typed in a code
    refreshed,\* the last basket step was apply_user_discounts
    faP, codeP, first   \* prices of the two discounts; which item is first (fixed at Init)

K  == <<faP, codeP, first>>
PR == <<pst, ptier, extP>>
BK == <<bd, codeOn>>

vars == <<status, tier, cur, ext, live, cov, PR, BK, refreshed, K>>

Init ==
    /\ status = "none" /\ tier = "none"
    /\ cur = [t \in Tiers |-> t # "t2"]     \* t0 and t1 are current, t2 is the replacement
    /\ ext = 0
    /\ live = (IF HasProgramReq THEN {1, 2} ELSE {1}) /\ cov = {}
    /\ pst = "none" /\ ptier = "none" /\ extP = 0
    /\ bd = "none" /\ codeOn = FALSE /\ refreshed = FALSE
    /\ faP \in (IF HasBasket THEN {1, 2} ELSE {1})
    /\ codeP \in (IF HasBasket THEN {1, 2} ELSE {1})
    /\ first \in (IF MultiItem THEN {"A", "B"} ELSE {"A"})

Approved  == status \in {"approved", "auto"}
PApproved == pst \in {"approved", "auto"}

\* Any step other than apply_user_discounts leaves the basket "not refreshed".
Dirty == refreshed' = FALSE

\* The save-signal for the course request: an approved/auto-approved save queues
\* the task, which POSTs a new external discount for every enrollable run of the
\* course when the tier is current and its amount is non-zero.
Saved(s, t) ==
    IF s \in {"approved", "auto"} /\ t # "none" /\ cur[t] /\ Disc[t] > 0
      THEN /\ ext' = IF ext < MaxExt THEN ext + 1 ELSE ext
           /\ cov' = cov \cup {r \in live : Crs[r] = "X"}
      ELSE UNCHANGED <<ext, cov>>

\* The same for the program request: every enrollable run of every course.
SavedP(s, t) ==
    IF s \in {"approved", "auto"} /\ t # "none" /\ cur[t] /\ Disc[t] > 0
      THEN /\ extP' = IF extP < MaxExt THEN extP + 1 ELSE extP
           /\ cov' = cov \cup live
      ELSE UNCHANGED <<extP, cov>>

(* --------------------------- course request ---------------------------- *)

\* Form submission, either first time or after a reset.
Submit(t, autoOk) ==
    /\ status \in {"none", "reset"}
    /\ cur[t]
    /\ LET s == IF Disc[t] = 0 \/ autoOk THEN "auto" ELSE "pending"
       IN /\ status' = s /\ Saved(s, t)
    /\ tier' = t /\ Dirty
    /\ UNCHANGED <<cur, live, PR, BK, K>>

\* Staff set a status (API PATCH / admin).
StaffSet(s) ==
    /\ status # "none" /\ s \in {"pending", "approved", "denied", "reset"} /\ s # status
    /\ status' = s /\ Saved(s, tier) /\ Dirty
    /\ UNCHANGED <<tier, cur, live, PR, BK, K>>

\* Any other save of an approved request (e.g. an admin edits the justification).
EditSave ==
    /\ status # "none" /\ Saved(status, tier) /\ Dirty
    /\ UNCHANGED <<status, tier, cur, live, PR, BK, K>>

\* Admin replaces a tier: the old one stops being current, the new one starts.
RetireTier ==
    /\ CanRetireTier /\ cur["t1"] /\ ~cur["t2"]
    /\ cur' = [cur EXCEPT !["t1"] = FALSE, !["t2"] = TRUE]
    /\ Dirty
    /\ UNCHANGED <<status, tier, ext, live, cov, PR, BK, K>>

(* --------------------------- program request --------------------------- *)

SubmitP(t, autoOk) ==
    /\ HasProgramReq /\ pst \in {"none", "reset"} /\ cur[t]
    /\ LET s == IF Disc[t] = 0 \/ autoOk THEN "auto" ELSE "pending"
       IN /\ pst' = s /\ SavedP(s, t)
    /\ ptier' = t /\ Dirty
    /\ UNCHANGED <<status, tier, cur, ext, live, BK, K>>

StaffSetP(s) ==
    /\ HasProgramReq /\ pst # "none" /\ s \in {"pending", "approved", "denied", "reset"} /\ s # pst
    /\ pst' = s /\ SavedP(s, ptier) /\ Dirty
    /\ UNCHANGED <<status, tier, cur, ext, live, ptier, BK, K>>

EditSaveP ==
    /\ HasProgramReq /\ pst # "none" /\ SavedP(pst, ptier) /\ Dirty
    /\ UNCHANGED <<status, tier, cur, ext, live, pst, ptier, BK, K>>

(* ------------------------------- new run ------------------------------- *)

\* A new enrollable run of course X is created. No hook creates discounts for it.
AddRun ==
    /\ CanAddRun /\ 3 \notin live /\ live' = live \cup {3} /\ Dirty
    /\ UNCHANGED <<status, tier, cur, ext, cov, PR, BK, K>>

(* -------------------------------- basket ------------------------------- *)

GetsDiscount == Approved /\ tier # "none" /\ cur[tier] /\ Disc[tier] > 0
GetsP == PApproved /\ ptier # "none" /\ cur[ptier] /\ Disc[ptier] > 0
GrantedAny == GetsDiscount \/ (HasProgramReq /\ GetsP)

Price(b) == IF b = "fa" THEN faP ELSE IF b = "code" THEN codeP ELSE 3

\* _apply_user_discounts_to_basket: drop the financial-assistance discount; stop if
\* another discount is applied; otherwise price from the first item only.
ApplyUser ==
    /\ HasBasket
    /\ LET kept == IF bd = "fa" THEN "none" ELSE bd
       IN bd' = IF kept # "none" THEN kept
                ELSE IF GrantedAny /\ first = "A" THEN "fa" ELSE "none"
    /\ refreshed' = TRUE
    /\ UNCHANGED <<status, tier, cur, ext, live, cov, PR, codeOn, K>>

\* apply_discount_to_basket for a typed code or a contract code: applied when the
\* basket has no discount, otherwise only if it prices at or below the applied one.
ApplyCode ==
    /\ HasBasket
    /\ bd' = IF bd = "none" THEN "code" ELSE IF codeP <= Price(bd) THEN "code" ELSE bd
    /\ codeOn' = TRUE /\ Dirty
    /\ UNCHANGED <<status, tier, cur, ext, live, cov, PR, K>>

Next ==
    \/ \E t \in Tiers, b \in BOOLEAN : Submit(t, b) \/ SubmitP(t, b)
    \/ \E s \in {"pending", "approved", "denied", "reset"} : StaffSet(s) \/ StaffSetP(s)
    \/ EditSave \/ EditSaveP \/ RetireTier \/ AddRun \/ ApplyUser \/ ApplyCode

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ status \in {"none", "pending", "approved", "auto", "denied", "reset"}
    /\ tier \in Tiers \cup {"none"} /\ cur \in [Tiers -> BOOLEAN] /\ ext \in 0..MaxExt
    /\ live \subseteq {1, 2, 3} /\ cov \subseteq {1, 2, 3}
    /\ pst \in {"none", "pending", "approved", "auto", "denied", "reset"}
    /\ ptier \in Tiers \cup {"none"} /\ extP \in 0..MaxExt
    /\ bd \in {"none", "fa", "code"} /\ codeOn \in BOOLEAN /\ refreshed \in BOOLEAN
    /\ faP \in 1..2 /\ codeP \in 1..2 /\ first \in {"A", "B"}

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

\* F5: wherever the learner is entitled to a discount (course request for a run of
\* X, or the program request for any run) every enrollable run has an external
\* discount, including runs that appeared after the approval.
InvNewRunCovered ==
    \A r \in live :
        ((Crs[r] = "X" /\ GetsDiscount) \/ (HasProgramReq /\ GetsP)) => r \in cov

\* F6: as F3 for the program request.
InvProgExternalMatchesStatus == extP > 0 => PApproved

\* F7: as F4 for the program request.
ActProgDenyClearsDiscount ==
    [][(pst' \in {"denied", "reset"}) => extP' = 0]_vars

\* F8: once the basket has been refreshed it carries the cheapest applicable
\* discount, whatever order the code and the refresh happened in.
MinAvail ==
    LET cands == {3} \cup (IF GrantedAny THEN {faP} ELSE {}) \cup (IF codeOn THEN {codeP} ELSE {})
    IN CHOOSE x \in cands : \A y \in cands : x <= y
InvRefreshPicksCheapest == refreshed => Price(bd) = MinAvail

\* F9: a refreshed basket of a learner with an approved discount has a discount.
InvRefreshAppliesFinaid == refreshed => (GrantedAny => bd # "none")
=============================================================================
