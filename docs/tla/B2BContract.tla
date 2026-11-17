---------------------------- MODULE B2BContract ----------------------------
(***************************************************************************)
(* One learner, one B2B contract C, one program Pc.                        *)
(*   Course X has runs rc (contract-only, in C) and rq (public).           *)
(*   Course Y has run rp (public).                                         *)
(*   Pc contains X and Y and is listed in C's programs.                    *)
(*                                                                         *)
(* Facts taken from the code:                                              *)
(*  - b2b.signals / upgrade_user_enrollments_for_contracts: on JOIN, active*)
(*    AUDIT enrollments in contract runs/programs become verified and are  *)
(*    tagged b2b_contract (only if untagged). Already-verified enrollments *)
(*    are not touched, so they are NOT tagged.                             *)
(*  - remove_user_contracts / reconcile_all_user_contracts delete the      *)
(*    membership rows; the post_add-only signal never fires, and nothing   *)
(*    changes the learner's enrollments.                                   *)
(*  - create_b2b_enrollment: $0 order, verified enrollment, tagged.        *)
(*  - downgrade_program_enrollment_and_verified_runs: run enrollments with *)
(*    b2b_contract set, or backed by a non-program fulfilled order, are    *)
(*    skipped; the top-level ProgramEnrollment is downgraded regardless of *)
(*    its b2b_contract.                                                    *)
(*  - defer_enrollment: new enrollment is not tagged; the PaidCourseRun    *)
(*    row (if any) moves to the new run; the old enrollment keeps its tag. *)
(*  Out of scope: seats, codes, dates, change_status, edX, Keycloak.       *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS CanLeave, HasDefer, HasReactivate

Runs == {"rc", "rq", "rp"}
ContractRuns == {"rc"}
Course == [r \in Runs |-> IF r = "rp" THEN "Y" ELSE "X"]

VARIABLES
    member,   \* learner is in contract C
    st, md,   \* run enrollment state/mode
    bc,       \* enrollment.b2b_contract is set
    orderB,   \* PaidCourseRun row backed by the $0 contract order points here
    paidRun,  \* PaidCourseRun row backed by a real purchase points here
    pst, pmd, \* Pc enrollment state/mode
    paidP     \* fulfilled PaidProgram for Pc

vars == <<member, st, md, bc, orderB, paidRun, pst, pmd, paidP>>

Init ==
    /\ member = FALSE
    /\ st = [r \in Runs |-> "none"] /\ md = [r \in Runs |-> "audit"]
    /\ bc = [r \in Runs |-> FALSE]
    /\ orderB = [r \in Runs |-> FALSE] /\ paidRun = [r \in Runs |-> FALSE]
    /\ pst = "none" /\ pmd = "audit" /\ paidP = FALSE

ActiveV(r) == st[r] = "active" /\ md[r] = "verified"
PActiveV == pst = "active" /\ pmd = "verified"

Entitled(r) ==
    \/ paidRun[r] \/ orderB[r] \/ paidP
    \/ (member /\ r \in ContractRuns)
PEntitled == paidP \/ member

(* --------------------------- membership ------------------------------- *)

Join ==
    /\ ~member /\ member' = TRUE
    /\ LET up(r) == r \in ContractRuns /\ st[r] = "active" /\ md[r] = "audit"
       IN /\ md' = [r \in Runs |-> IF up(r) THEN "verified" ELSE md[r]]
          /\ bc' = [r \in Runs |-> IF up(r) THEN TRUE ELSE bc[r]]
    /\ pmd' = IF pst = "active" /\ pmd = "audit" THEN "verified" ELSE pmd
    /\ UNCHANGED <<st, orderB, paidRun, pst, paidP>>

Leave ==
    /\ CanLeave /\ member /\ member' = FALSE
    /\ UNCHANGED <<st, md, bc, orderB, paidRun, pst, pmd, paidP>>

(* ---------------------------- run actions ------------------------------ *)

EnrollAudit(r) ==
    /\ st[r] # "active"
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "audit"]
    /\ UNCHANGED <<member, bc, orderB, paidRun, pst, pmd, paidP>>

\* Public purchase of a run (rq or rp).
BuyRun(r) ==
    /\ r \notin ContractRuns /\ ~paidRun[r] /\ ~orderB[r]
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "verified"]
    /\ paidRun' = [paidRun EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<member, bc, orderB, pst, pmd, paidP>>

\* create_b2b_enrollment for a contract run.
ContractEnroll(r) ==
    /\ member /\ r \in ContractRuns /\ ~ActiveV(r) /\ ~orderB[r]
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "verified"]
    /\ bc' = [bc EXCEPT ![r] = TRUE] /\ orderB' = [orderB EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<member, paidRun, pst, pmd, paidP>>

\* deactivate_run_enrollment: mode and tag kept, all PaidCourseRun rows deleted.
Unenroll(r) ==
    /\ st[r] = "active"
    /\ st' = [st EXCEPT ![r] = "inactive"]
    /\ orderB' = [orderB EXCEPT ![r] = FALSE]
    /\ paidRun' = [paidRun EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<member, md, bc, pst, pmd, paidP>>

ReactivateFromEdx(r) ==
    /\ HasReactivate /\ st[r] = "inactive"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ UNCHANGED <<member, md, bc, orderB, paidRun, pst, pmd, paidP>>

\* defer_enrollment(rc -> rq): same course, verified source.
Defer(f, t) ==
    /\ HasDefer /\ f # t /\ Course[f] = Course[t]
    /\ ActiveV(f) /\ ~ActiveV(t)
    /\ st' = [r \in Runs |-> IF r = t THEN "active" ELSE st[r]]
    /\ md' = [r \in Runs |-> IF r = t THEN "verified" ELSE IF r = f THEN "audit" ELSE md[r]]
    /\ orderB' = [r \in Runs |-> IF orderB[f] THEN (IF r = f THEN FALSE ELSE IF r = t THEN TRUE ELSE orderB[r]) ELSE orderB[r]]
    /\ paidRun' = [r \in Runs |-> IF ~orderB[f] /\ paidRun[f]
                                     THEN (IF r = f THEN FALSE ELSE IF r = t THEN TRUE ELSE paidRun[r])
                                     ELSE paidRun[r]]
    /\ UNCHANGED <<member, bc, pst, pmd, paidP>>

(* -------------------------- program actions --------------------------- *)

EnrollProgAudit ==
    /\ pst # "active"
    /\ pst' = "active" /\ pmd' = "audit"
    /\ UNCHANGED <<member, st, md, bc, orderB, paidRun, paidP>>

\* Purchase: verified program enrollment (tag untouched), then upgrade active
\* audit run enrollments for the program's courses.
BuyProgram ==
    /\ ~paidP /\ paidP' = TRUE
    /\ pst' = "active" /\ pmd' = "verified"
    /\ \E U \in SUBSET {r \in Runs : st[r] = "active" /\ md[r] = "audit"} :
         md' = [r \in Runs |-> IF r \in U THEN "verified" ELSE md[r]]
    /\ UNCHANGED <<member, st, bc, orderB, paidRun>>

RefundProgram ==
    /\ paidP /\ paidP' = FALSE
    /\ pmd' = IF PActiveV THEN "audit" ELSE pmd      \* b2b_contract not consulted
    /\ LET down(r) == ActiveV(r) /\ ~bc[r] /\ ~paidRun[r] /\ ~orderB[r]
       IN md' = [r \in Runs |-> IF down(r) THEN "audit" ELSE md[r]]
    /\ UNCHANGED <<member, st, bc, orderB, paidRun, pst>>

Next ==
    \/ Join \/ Leave \/ EnrollProgAudit \/ BuyProgram \/ RefundProgram
    \/ \E r \in Runs : EnrollAudit(r) \/ BuyRun(r) \/ ContractEnroll(r)
                       \/ Unenroll(r) \/ ReactivateFromEdx(r)
    \/ \E f, t \in Runs : Defer(f, t)

Spec == Init /\ [][Next]_vars

\* pmd' is constrained twice in RefundProgram/BuyProgram only via disjoint
\* variables; TypeOK guards against accidental over-constraint.
TypeOK ==
    /\ member \in BOOLEAN /\ paidP \in BOOLEAN
    /\ st \in [Runs -> {"none", "active", "inactive"}]
    /\ md \in [Runs -> {"audit", "verified"}]
    /\ bc \in [Runs -> BOOLEAN] /\ orderB \in [Runs -> BOOLEAN] /\ paidRun \in [Runs -> BOOLEAN]
    /\ pst \in {"none", "active", "inactive"} /\ pmd \in {"audit", "verified"}

\* I1: nobody holds an active verified enrollment they have no entitlement to.
InvNoFreeVerified ==
    /\ \A r \in Runs : ActiveV(r) => Entitled(r)
    /\ PActiveV => PEntitled

\* I2: contract-tagged verified access requires current contract membership.
InvNoStaleContractAccess == \A r \in Runs : (ActiveV(r) /\ bc[r]) => member

\* A1: a step never downgrades an enrollment the learner is still entitled to.
ActNoLostEntitlement ==
    [][/\ \A r \in Runs : (ActiveV(r) /\ Entitled(r)') =>
            ~(st'[r] = "active" /\ md'[r] = "audit")
       /\ (PActiveV /\ PEntitled') => ~(pst' = "active" /\ pmd' = "audit")]_vars

\* A2: same as A1 but runs only (program enrollments excluded), so run-level
\* flaws are not masked by the program-level one.
ActNoLostRunEntitlement ==
    [][\A r \in Runs : (ActiveV(r) /\ Entitled(r)') =>
            ~(st'[r] = "active" /\ md'[r] = "audit")]_vars
=============================================================================
