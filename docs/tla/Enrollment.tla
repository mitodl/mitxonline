---------------------------- MODULE Enrollment ----------------------------
(***************************************************************************)
(* Abstract model of MITx Online course-run and program enrollment, as     *)
(* implemented in courses/api.py and ecommerce/api.py.                     *)
(*                                                                         *)
(* One learner. Three runs (one course each) and two programs, where       *)
(* program Q is nested inside program P:                                   *)
(*     P directly holds r1, r3 and contains Q;  Q directly holds r2.       *)
(*                                                                         *)
(* Abstractions (deliberate):                                              *)
(*   - Orders are reduced to booleans: paidRun[r] means a fulfilled,       *)
(*     non-program PaidCourseRun exists; paid[p] means a fulfilled         *)
(*     PaidProgram exists.                                                 *)
(*   - B2B, export compliance, country blocks, dates and certificates are  *)
(*     out of scope. Upgrade deadlines are modeled as "any subset of the   *)
(*     eligible runs may be upgraded".                                     *)
(*   - Each Python function is one atomic step (no mid-function failure).  *)
(*   - Eligibility upgrade models only a program's direct courses.         *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    NoAuditRuns,       \* runs with no free audit track
    NoAuditProgs,      \* programs with no free audit track
    EdxCanFail,        \* downgrade calls to edX may fail (keep_failed_enrollments=True)
    HasEdxReconcile,   \* a retry job eventually re-pushes local state to edX
    RespectOtherProgs  \* program refund keeps runs another paid program still covers
                       \* (FALSE = behavior in PR #4284: only direct run purchases
                       \* exempt a run, so $0 orders from a separately bought
                       \* nested/parent program do not count)

Runs  == {"r1", "r2", "r3"}
Progs == {"P", "Q"}
Direct == [p \in Progs |-> IF p = "P" THEN {"r1", "r3"} ELSE {"r2"}]
Tree   == [p \in Progs |-> IF p = "P" THEN {"P", "Q"} ELSE {"Q"}]
RunsIn(p) == UNION {Direct[q] : q \in Tree[p]}

HasAuditR(r) == r \notin NoAuditRuns
HasAuditP(p) == p \notin NoAuditProgs

VARIABLES
    rState,   \* run enrollment: "none" | "active" | "inactive"
    rMode,    \* "audit" | "verified"  (kept when inactive, as in the code)
    paidRun,  \* [Runs -> BOOLEAN]  independent paid run purchase
    edx,      \* what edX believes: "none" | "audit" | "verified"
    pState,   \* program enrollment: "none" | "active" | "inactive"
    pMode,
    paid      \* [Progs -> BOOLEAN]  fulfilled program purchase

vars == <<rState, rMode, paidRun, edx, pState, pMode, paid>>

Init ==
    /\ rState  = [r \in Runs  |-> "none"]
    /\ rMode   = [r \in Runs  |-> "audit"]
    /\ paidRun = [r \in Runs  |-> FALSE]
    /\ edx     = [r \in Runs  |-> "none"]
    /\ pState  = [p \in Progs |-> "none"]
    /\ pMode   = [p \in Progs |-> "audit"]
    /\ paid    = [p \in Progs |-> FALSE]

ActiveVerifiedRun(r) == rState[r] = "active" /\ rMode[r] = "verified"
ActiveVerifiedProg(p) == pState[p] = "active" /\ pMode[p] = "verified"

\* A learner may legitimately hold verified in r iff they bought r, or bought
\* any program whose (recursive) tree contains r.
Entitled(r) == paidRun[r] \/ \E q \in Progs : paid[q] /\ r \in RunsIn(q)

(* ------------------------- run-level actions ------------------------- *)

\* create_run_enrollments(mode=audit): new, or reactivate (sets mode to audit)
EnrollAudit(r) ==
    /\ HasAuditR(r) /\ rState[r] # "active"
    /\ rState' = [rState EXCEPT ![r] = "active"]
    /\ rMode'  = [rMode  EXCEPT ![r] = "audit"]
    /\ edx'    = [edx    EXCEPT ![r] = "audit"]
    /\ UNCHANGED <<paidRun, pState, pMode, paid>>

\* Learner pays for the run itself.
BuyRun(r) ==
    /\ ~paidRun[r]
    /\ rState'  = [rState  EXCEPT ![r] = "active"]
    /\ rMode'   = [rMode   EXCEPT ![r] = "verified"]
    /\ paidRun' = [paidRun EXCEPT ![r] = TRUE]
    /\ edx'     = [edx     EXCEPT ![r] = "verified"]
    /\ UNCHANGED <<pState, pMode, paid>>

\* deactivate_run_enrollment: mode is NOT reset, PaidCourseRun rows deleted.
UnenrollRun(r) ==
    /\ rState[r] = "active"
    /\ rState'  = [rState  EXCEPT ![r] = "inactive"]
    /\ paidRun' = [paidRun EXCEPT ![r] = FALSE]
    /\ edx'     = [edx     EXCEPT ![r] = "none"]
    /\ UNCHANGED <<rMode, pState, pMode, paid>>

\* create_local_enrollment(reactivate=True): reactivates, mode untouched.
ReactivateFromEdx(r) ==
    /\ rState[r] = "inactive"
    /\ rState' = [rState EXCEPT ![r] = "active"]
    /\ edx'    = [edx    EXCEPT ![r] = "audit"]
    /\ UNCHANGED <<rMode, paidRun, pState, pMode, paid>>

\* create_verified_program_course_run_enrollment: $0 order against program q.
\* The code checks only that the learner has an ACTIVE VERIFIED enrollment in q
\* (_get_verified_program_course_run_product_and_discount), not that q was paid.
EnrollVerifiedViaProgram(r, q) ==
    /\ r \in RunsIn(q) /\ ActiveVerifiedProg(q)
    /\ ~ActiveVerifiedRun(r)
    /\ rState' = [rState EXCEPT ![r] = "active"]
    /\ rMode'  = [rMode  EXCEPT ![r] = "verified"]
    /\ edx'    = [edx    EXCEPT ![r] = "verified"]
    \* reconcile_verified_program_enrollments: nested programs become verified
    /\ pState' = [p \in Progs |-> IF p \in Tree[q] THEN "active" ELSE pState[p]]
    /\ pMode'  = [p \in Progs |-> IF p \in Tree[q] THEN "verified" ELSE pMode[p]]
    /\ UNCHANGED <<paidRun, paid>>

\* downgrade_learner_from_order: any refund of a direct run order forces the
\* enrollment to audit (if it is active), whether or not a program still
\* entitles the learner, and whether or not the run has an audit track.
RefundRun(r, failEdx) ==
    /\ paidRun[r]
    /\ (failEdx => EdxCanFail)
    /\ paidRun' = [paidRun EXCEPT ![r] = FALSE]
    /\ IF rState[r] = "active"
         THEN /\ rMode' = [rMode EXCEPT ![r] = "audit"]
              /\ edx'   = IF failEdx THEN edx ELSE [edx EXCEPT ![r] = "audit"]
         ELSE UNCHANGED <<rMode, edx>>
    /\ UNCHANGED <<rState, pState, pMode, paid>>

(* ----------------------- program-level actions ------------------------ *)

\* create_program_enrollments(audit)
EnrollProgAudit(p) ==
    /\ pState[p] # "active"
    /\ pState' = [pState EXCEPT ![p] = "active"]
    /\ pMode'  = [pMode  EXCEPT ![p] = "audit"]
    /\ UNCHANGED <<rState, rMode, paidRun, edx, paid>>

\* ProgramEnrollmentViewSet.destroy: blocked while a fulfilled PaidProgram exists.
UnenrollProg(p) ==
    /\ pState[p] = "active" /\ ~paid[p]
    /\ pState' = [pState EXCEPT ![p] = "inactive"]
    /\ UNCHANGED <<rState, rMode, paidRun, edx, pMode, paid>>

\* _create_program_enrollment hook: verified program enrollment, then
\* upgrade_audit_run_enrollments_for_program_purchase. That function filters on
\* course__in_programs__program=program, i.e. DIRECT courses only.
BuyProgram(p) ==
    /\ ~paid[p]
    /\ \E U \in SUBSET {r \in Direct[p] : rState[r] = "active" /\ rMode[r] = "audit"} :
        /\ rMode' = [r \in Runs |-> IF r \in U THEN "verified" ELSE rMode[r]]
        /\ edx'   = [r \in Runs |-> IF r \in U THEN "verified" ELSE edx[r]]
    /\ paid'   = [paid   EXCEPT ![p] = TRUE]
    /\ pState' = [pState EXCEPT ![p] = "active"]
    /\ pMode'  = [pMode  EXCEPT ![p] = "verified"]
    /\ UNCHANGED <<rState, paidRun>>

\* upgrade_program_enrollment_if_eligible: no payment check, no active check.
UpgradeProgIfEligible(p) ==
    /\ pState[p] # "none" /\ pMode[p] # "verified"
    /\ \A s \in Direct[p] : ActiveVerifiedRun(s)
    /\ pMode' = [pMode EXCEPT ![p] = "verified"]
    /\ UNCHANGED <<rState, rMode, paidRun, edx, pState, paid>>

\* downgrade_program_enrollment_and_verified_runs
RefundProgram(p, F) ==
    /\ paid[p]
    /\ F \subseteq RunsIn(p)
    /\ (F # {} => EdxCanFail)
    /\ paid' = [paid EXCEPT ![p] = FALSE]
    /\ LET progDown(q) == ActiveVerifiedProg(q) /\ (q = p \/ ~paid[q])
           otherProg(r) == \E q \in Progs \ {p} : paid[q] /\ r \in RunsIn(q)
           runDown(r)  == r \in RunsIn(p) /\ ActiveVerifiedRun(r) /\ ~paidRun[r]
                          /\ ~(RespectOtherProgs /\ otherProg(r))
       IN /\ pMode' = [q \in Progs |->
                IF q \in Tree[p] /\ progDown(q) /\ HasAuditP(q) THEN "audit" ELSE pMode[q]]
          /\ pState' = [q \in Progs |->
                IF q \in Tree[p] /\ progDown(q) /\ ~HasAuditP(q) THEN "inactive" ELSE pState[q]]
          /\ rMode' = [r \in Runs |->
                IF runDown(r) /\ HasAuditR(r) THEN "audit" ELSE rMode[r]]
          /\ rState' = [r \in Runs |->
                IF runDown(r) /\ ~HasAuditR(r) THEN "inactive" ELSE rState[r]]
          /\ edx' = [r \in Runs |->
                IF runDown(r) /\ r \notin F THEN (IF HasAuditR(r) THEN "audit" ELSE "none")
                ELSE edx[r]]
    /\ UNCHANGED paidRun

\* openedx.api retry of edx_enrolled=False rows (pushes local state to edX).
EdxReconcile(r) ==
    /\ HasEdxReconcile
    /\ edx[r] # (IF rState[r] = "active" THEN rMode[r] ELSE "none")
    /\ edx' = [edx EXCEPT ![r] = IF rState[r] = "active" THEN rMode[r] ELSE "none"]
    /\ UNCHANGED <<rState, rMode, paidRun, pState, pMode, paid>>

Next ==
    \/ \E r \in Runs : EnrollAudit(r) \/ BuyRun(r) \/ UnenrollRun(r)
                       \/ ReactivateFromEdx(r) \/ EdxReconcile(r)
                       \/ \E b \in BOOLEAN : RefundRun(r, b)
    \/ \E r \in Runs, q \in Progs : EnrollVerifiedViaProgram(r, q)
    \/ \E p \in Progs : EnrollProgAudit(p) \/ UnenrollProg(p) \/ BuyProgram(p)
                        \/ UpgradeProgIfEligible(p)
                        \/ \E F \in SUBSET Runs : RefundProgram(p, F)

Spec == Init /\ [][Next]_vars

(* ---------------------------- properties ------------------------------ *)

TypeOK ==
    /\ rState \in [Runs -> {"none", "active", "inactive"}]
    /\ rMode  \in [Runs -> {"audit", "verified"}]
    /\ paidRun \in [Runs -> BOOLEAN]
    /\ edx    \in [Runs -> {"none", "audit", "verified"}]
    /\ pState \in [Progs -> {"none", "active", "inactive"}]
    /\ pMode  \in [Progs -> {"audit", "verified"}]
    /\ paid   \in [Progs -> BOOLEAN]

\* I1: nobody holds an active verified run enrollment without paying for it.
InvNoFreeVerifiedRun == \A r \in Runs : ActiveVerifiedRun(r) => Entitled(r)

\* I2: edX never grants the verified track to someone who is not entitled.
InvNoFreeVerifiedInEdx == \A r \in Runs : edx[r] = "verified" => Entitled(r)

\* I3: an active enrollment is never in a mode its run/program does not offer.
InvModeExists ==
    /\ \A r \in Runs  : rState[r] = "active" /\ rMode[r] = "audit" => HasAuditR(r)
    /\ \A p \in Progs : pState[p] = "active" /\ pMode[p] = "audit" => HasAuditP(p)

\* I4: local and edX modes agree once everything has settled.
InvEdxMatchesLocal ==
    \A r \in Runs : edx[r] = (IF rState[r] = "active" THEN rMode[r] ELSE "none")

\* I5: an active verified program enrollment is paid for, nested under a paid
\* program, or earned (all direct courses verified right now).
InvProgVerifiedBacked ==
    \A p \in Progs : ActiveVerifiedProg(p) =>
        \/ \E q \in Progs : paid[q] /\ p \in Tree[q]
        \/ \A s \in Direct[p] : ActiveVerifiedRun(s)

\* A1 (action property): a transition never drops a run from verified to audit
\* while the learner is still entitled to verified in it.
ActNoLostEntitlement ==
    [][\A r \in Runs :
        (ActiveVerifiedRun(r) /\ Entitled(r)')
            => ~(rState'[r] = "active" /\ rMode'[r] = "audit")]_vars

\* A2 (action property): upgrade_program_enrollment_if_eligible does not check
\* that the program enrollment is active, so an inactive one can be made verified.
ActNoUpgradeOfInactiveProgram ==
    [][paid' = paid =>
        \A p \in Progs : ~(pState[p] = "inactive" /\ pMode[p] # "verified"
                            /\ pMode'[p] = "verified")]_vars

\* A3 (action property; regression for the review comment on PR #4284 about a
\* separately bought nested program N whose parent P is refunded, and the reverse):
\* refunding a program never downgrades a run the learner
\* is still entitled to through ANOTHER paid program or a direct purchase.
ActProgramRefundKeepsOtherEntitlement ==
    [][(paid # paid') => \A r \in Runs :
        (ActiveVerifiedRun(r) /\ Entitled(r)')
            => ~(rState'[r] = "active" /\ rMode'[r] = "audit")
               /\ ~(rState'[r] = "inactive")]_vars
=============================================================================
