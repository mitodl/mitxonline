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
(*  Out of scope: seats, codes, change_status, edX, Keycloak.              *)
(*                                                                         *)
(* Optional scenarios (all default to the single-contract behaviour above):*)
(*  TwoContracts   a second contract D (another org) with its own run rd;  *)
(*                 the learner may be in C, D or both.                     *)
(*  SharedRun      rc and Pc are in BOTH contracts (needs TwoContracts).   *)
(*  DateChange     a contract's dates may lapse and be renewed. Code that  *)
(*                 reads user.b2b_contracts / organization.contracts goes  *)
(*                 through the date-filtering related manager, so         *)
(*                 add_user_contracts / remove_user_contracts only see     *)
(*                 currently valid contracts. Enrollments are not touched. *)
(*  LeaveSkipsInactive  org-leave removal only drops memberships of valid   *)
(*                 contracts (remove_user_contracts' real behaviour).      *)
(*  ContractRefund an admin may refund the $0 contract order; the code     *)
(*                 path (downgrade_learner_from_order) has no B2B check.   *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS CanLeave, HasDefer, HasReactivate,
          TwoContracts, SharedRun, DateChange, LeaveSkipsInactive, ContractRefund

ASSUME SharedRun => TwoContracts

Contracts == IF TwoContracts THEN {"C", "D"} ELSE {"C"}
Runs == {"rc", "rq", "rp"} \cup (IF TwoContracts THEN {"rd"} ELSE {})
ContractsOf(r) ==
    CASE r = "rc" -> {"C"} \cup (IF SharedRun THEN {"D"} ELSE {})
      [] r = "rd" -> {"D"}
      [] OTHER -> {}
ContractRuns == {r \in Runs : ContractsOf(r) # {}}
ProgContracts == {"C"} \cup (IF SharedRun THEN {"D"} ELSE {})
Course == [r \in Runs |-> CASE r = "rp" -> "Y" [] r = "rd" -> "Z" [] OTHER -> "X"]
ProgCourses == {"X", "Y"}

VARIABLES
    member,   \* contracts the learner is in (UserB2BContract rows)
    live,     \* contracts currently valid by their dates (and active flag)
    inOrg,    \* contracts whose organization the learner is in (per contract)
    st, md,   \* run enrollment state/mode
    bc,       \* enrollment.b2b_contract: a contract or "none"
    orderB,   \* PaidCourseRun row backed by the $0 contract order points here
    paidRun,  \* PaidCourseRun row backed by a real purchase points here
    pst, pmd, \* Pc enrollment state/mode
    paidP     \* fulfilled PaidProgram for Pc

vars == <<member, live, inOrg, st, md, bc, orderB, paidRun, pst, pmd, paidP>>

Init ==
    /\ member = {} /\ live = Contracts /\ inOrg = {}
    /\ st = [r \in Runs |-> "none"] /\ md = [r \in Runs |-> "audit"]
    /\ bc = [r \in Runs |-> "none"]
    /\ orderB = [r \in Runs |-> FALSE] /\ paidRun = [r \in Runs |-> FALSE]
    /\ pst = "none" /\ pmd = "audit" /\ paidP = FALSE

ActiveV(r) == st[r] = "active" /\ md[r] = "verified"
PActiveV == pst = "active" /\ pmd = "verified"

Entitled(r) ==
    \/ paidRun[r] \/ orderB[r] \/ paidP
    \/ (member \cap ContractsOf(r) # {})
PEntitled == paidP \/ (member \cap ProgContracts # {})

(* --------------------------- membership ------------------------------- *)

\* add_user_contracts + upgrade_user_enrollments_for_contracts. add_user_contracts
\* reads organization.contracts, which only lists currently valid contracts.
Join(c) ==
    /\ c \in live /\ c \notin member
    /\ member' = member \cup {c} /\ inOrg' = inOrg \cup {c}
    /\ LET up(r) == c \in ContractsOf(r) /\ st[r] = "active" /\ md[r] = "audit"
       IN /\ md' = [r \in Runs |-> IF up(r) THEN "verified" ELSE md[r]]
          /\ bc' = [r \in Runs |-> IF up(r) /\ bc[r] = "none" THEN c ELSE bc[r]]
    /\ pmd' = IF c \in ProgContracts /\ pst = "active" /\ pmd = "audit"
              THEN "verified" ELSE pmd
    /\ UNCHANGED <<live, st, orderB, paidRun, pst, paidP>>

\* Leaving the organization: remove_user_contracts deletes the membership rows of
\* the org's contracts, but only the ones its date-filtered manager returns.
Leave(c) ==
    /\ CanLeave /\ c \in member
    /\ member' = IF LeaveSkipsInactive /\ c \notin live THEN member ELSE member \ {c}
    /\ inOrg' = inOrg \ {c}
    /\ UNCHANGED <<live, st, md, bc, orderB, paidRun, pst, pmd, paidP>>

\* Contract dates lapse or are renewed (admin edits dates / the clock passes).
Lapse(c) ==
    /\ DateChange /\ c \in live /\ live' = live \ {c}
    /\ UNCHANGED <<member, inOrg, st, md, bc, orderB, paidRun, pst, pmd, paidP>>

Renew(c) ==
    /\ DateChange /\ c \notin live /\ live' = live \cup {c}
    /\ UNCHANGED <<member, inOrg, st, md, bc, orderB, paidRun, pst, pmd, paidP>>

(* ---------------------------- run actions ------------------------------ *)

EnrollAudit(r) ==
    /\ st[r] # "active"
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "audit"]
    /\ UNCHANGED <<member, live, inOrg, bc, orderB, paidRun, pst, pmd, paidP>>

\* Public purchase of a run (rq or rp).
BuyRun(r) ==
    /\ r \notin ContractRuns /\ ~paidRun[r] /\ ~orderB[r]
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "verified"]
    /\ paidRun' = [paidRun EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<member, live, inOrg, bc, orderB, pst, pmd, paidP>>

\* create_b2b_enrollment for a contract run, through a contract the learner is in
\* that is valid now (user.b2b_contracts and active_objects both filter dates).
\* Several candidate contracts need an explicit contract_slug; any one may be chosen.
ContractEnroll(r, c) ==
    /\ c \in member \cap ContractsOf(r) \cap live /\ ~ActiveV(r) /\ ~orderB[r]
    /\ st' = [st EXCEPT ![r] = "active"] /\ md' = [md EXCEPT ![r] = "verified"]
    /\ bc' = [bc EXCEPT ![r] = c] /\ orderB' = [orderB EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<member, live, inOrg, paidRun, pst, pmd, paidP>>

\* downgrade_learner_from_order for the contract's $0 order: no B2B check, so the
\* enrollment goes back to audit although the learner is still a member.
RefundContractOrder(r) ==
    /\ ContractRefund /\ orderB[r]
    /\ orderB' = [orderB EXCEPT ![r] = FALSE]
    /\ md' = [md EXCEPT ![r] = IF st[r] = "active" THEN "audit" ELSE md[r]]
    /\ UNCHANGED <<member, live, inOrg, st, bc, paidRun, pst, pmd, paidP>>

\* deactivate_run_enrollment: mode and tag kept, all PaidCourseRun rows deleted.
Unenroll(r) ==
    /\ st[r] = "active"
    /\ st' = [st EXCEPT ![r] = "inactive"]
    /\ orderB' = [orderB EXCEPT ![r] = FALSE]
    /\ paidRun' = [paidRun EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<member, live, inOrg, md, bc, pst, pmd, paidP>>

ReactivateFromEdx(r) ==
    /\ HasReactivate /\ st[r] = "inactive"
    /\ st' = [st EXCEPT ![r] = "active"]
    /\ UNCHANGED <<member, live, inOrg, md, bc, orderB, paidRun, pst, pmd, paidP>>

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
    /\ UNCHANGED <<member, live, inOrg, bc, pst, pmd, paidP>>

(* -------------------------- program actions --------------------------- *)

EnrollProgAudit ==
    /\ pst # "active"
    /\ pst' = "active" /\ pmd' = "audit"
    /\ UNCHANGED <<member, live, inOrg, st, md, bc, orderB, paidRun, paidP>>

\* Purchase: verified program enrollment (tag untouched), then upgrade active
\* audit run enrollments for the program's courses.
BuyProgram ==
    /\ ~paidP /\ paidP' = TRUE
    /\ pst' = "active" /\ pmd' = "verified"
    /\ \E U \in SUBSET {r \in Runs : Course[r] \in ProgCourses /\ st[r] = "active" /\ md[r] = "audit"} :
         md' = [r \in Runs |-> IF r \in U THEN "verified" ELSE md[r]]
    /\ UNCHANGED <<member, live, inOrg, st, bc, orderB, paidRun>>

RefundProgram ==
    /\ paidP /\ paidP' = FALSE
    /\ pmd' = IF PActiveV THEN "audit" ELSE pmd      \* b2b_contract not consulted
    /\ LET down(r) == Course[r] \in ProgCourses /\ ActiveV(r) /\ bc[r] = "none"
                       /\ ~paidRun[r] /\ ~orderB[r]
       IN md' = [r \in Runs |-> IF down(r) THEN "audit" ELSE md[r]]
    /\ UNCHANGED <<member, live, inOrg, st, bc, orderB, paidRun, pst>>

Next ==
    \/ EnrollProgAudit \/ BuyProgram \/ RefundProgram
    \/ \E c \in Contracts : Join(c) \/ Leave(c) \/ Lapse(c) \/ Renew(c)
    \/ \E r \in Runs : EnrollAudit(r) \/ BuyRun(r) \/ Unenroll(r)
                       \/ ReactivateFromEdx(r) \/ RefundContractOrder(r)
    \/ \E r \in Runs, c \in Contracts : ContractEnroll(r, c)
    \/ \E f, t \in Runs : Defer(f, t)

Spec == Init /\ [][Next]_vars

\* pmd' is constrained twice in RefundProgram/BuyProgram only via disjoint
\* variables; TypeOK guards against accidental over-constraint.
TypeOK ==
    /\ member \subseteq Contracts /\ live \subseteq Contracts /\ inOrg \subseteq Contracts
    /\ paidP \in BOOLEAN
    /\ st \in [Runs -> {"none", "active", "inactive"}]
    /\ md \in [Runs -> {"audit", "verified"}]
    /\ bc \in [Runs -> Contracts \cup {"none"}]
    /\ orderB \in [Runs -> BOOLEAN] /\ paidRun \in [Runs -> BOOLEAN]
    /\ pst \in {"none", "active", "inactive"} /\ pmd \in {"audit", "verified"}

\* I1: nobody holds an active verified enrollment they have no entitlement to.
InvNoFreeVerified ==
    /\ \A r \in Runs : ActiveV(r) => Entitled(r)
    /\ PActiveV => PEntitled

\* I2: contract-tagged verified access requires current membership of the tagged
\* contract.
InvNoStaleContractAccess ==
    \A r \in Runs : (ActiveV(r) /\ bc[r] # "none") => bc[r] \in member

\* I2b: tagged verified access is covered by a membership in SOME contract that
\* contains the run, so a stale tag alone (the learner is still in another
\* contract holding the run) is not reported.
InvTaggedAccessHasMembership ==
    \A r \in Runs : (ActiveV(r) /\ bc[r] # "none") => member \cap ContractsOf(r) # {}

\* I3: a membership row implies the learner is still in that contract's org.
InvMemberImpliesInOrg == member \subseteq inOrg

\* I4: contract-tagged verified access requires the tagged contract to still be
\* valid by its dates.
InvNoAccessAfterContractEnd ==
    \A r \in Runs : (ActiveV(r) /\ bc[r] # "none") => bc[r] \in live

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

\* A3: refunding the $0 contract order of a run the learner is still entitled to
\* (member of the contract) does not downgrade the enrollment. (Defer moves the
\* order too, so run this property without HasDefer.)
ActContractOrderRefundKeepsEntitlement ==
    [][\A r \in Runs :
        (ActiveV(r) /\ orderB[r] /\ ~orderB'[r] /\ st'[r] = "active" /\ Entitled(r)')
            => md'[r] = "verified"]_vars
=============================================================================
