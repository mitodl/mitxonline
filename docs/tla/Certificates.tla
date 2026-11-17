----------------------------- MODULE Certificates -----------------------------
(***************************************************************************)
(* Grades, course-run certificates and program certificates, and how they  *)
(* interact with enrollment mode, refunds and revocation.                   *)
(*                                                                         *)
(* Learner, program P requiring course c1 and course c2.                    *)
(*   r1: run of c1, offers the verified mode (certificate-bearing).         *)
(*   r2: run of c2, free only (no verified mode); counts via passing grade. *)
(*                                                                         *)
(* Code facts (courses/api.py, courses/models.py, courses/signals.py):      *)
(*  - generate_course_run_certificates -> ensure_course_run_grade copies    *)
(*    the edX grade unless set_by_admin, then process_course_run_grade_     *)
(*    certificate: grade 0.0 DELETES the certificate through .objects, the  *)
(*    manager that hides revoked ones, so a revoked certificate survives;   *)
(*    else it creates one if is_certificate_eligible (passed AND an active  *)
(*    paid-mode enrollment); an existing certificate is left as it is.      *)
(*  - override_user_grade sets passed only with should_force_pass, and sets *)
(*    set_by_admin, which freezes the grade against later edX syncs.        *)
(*  - generate_program_certificate needs an active VERIFIED program         *)
(*    enrollment, no existing certificate, and _has_earned_program_cert:    *)
(*    per course, an active enrollment with change_status NULL plus an      *)
(*    unrevoked run certificate, or a passing grade in a run with no        *)
(*    verified mode.                                                        *)
(*  - Revocation happens only through admin / management commands. Refund,  *)
(*    downgrade and unenroll code never touches certificates.               *)
(*  - Refund downgrades the verified r1 enrollment to audit and sets        *)
(*    change_status "refunded" (program refund: unless paid separately).    *)
(***************************************************************************)
EXTENDS Naturals

VARIABLES
    st1, md1, cs1, paidRun,   \* r1 enrollment: state, mode, change_status, separate purchase
    edx,                      \* edX's grade for r1: "zero" | "fail" | "pass"
    L, adm,                   \* local r1 grade: "none"|"zero"|"fail"|"pass"; set_by_admin
    cert, revOnce,            \* r1 certificate: "none"|"issued"|"revoked"; revoked at some point
    st2, pass2,               \* r2 enrollment state, locally passing grade
    pst, pmd, paidP,          \* program enrollment state/mode, fulfilled program purchase
    pcert, prevOnce           \* program certificate, revoked at some point

vars == <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2,
          pst, pmd, paidP, pcert, prevOnce>>

Init ==
    /\ st1 = "none" /\ md1 = "audit" /\ cs1 = "none" /\ paidRun = FALSE
    /\ edx = "zero" /\ L = "none" /\ adm = FALSE
    /\ cert = "none" /\ revOnce = FALSE
    /\ st2 = "none" /\ pass2 = FALSE
    /\ pst = "none" /\ pmd = "audit" /\ paidP = FALSE
    /\ pcert = "none" /\ prevOnce = FALSE

PaidActive1 == st1 = "active" /\ md1 = "verified"

(* ----------------------------- enrollment ------------------------------ *)

EnrollAudit1 ==
    /\ st1 # "active"
    /\ st1' = "active" /\ md1' = "audit" /\ cs1' = "none"
    /\ UNCHANGED <<paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

BuyRun1 ==
    /\ ~paidRun
    /\ st1' = "active" /\ md1' = "verified" /\ cs1' = "none" /\ paidRun' = TRUE
    /\ UNCHANGED <<edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

Unenroll1 ==
    /\ st1 = "active"
    /\ st1' = "inactive" /\ cs1' = "unenrolled" /\ paidRun' = FALSE
    /\ UNCHANGED <<md1, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

\* downgrade_learner_from_order: active enrollment goes to audit, change_status refunded.
RefundRun1 ==
    /\ paidRun /\ paidRun' = FALSE
    /\ IF st1 = "active" THEN /\ md1' = "audit" /\ cs1' = "refunded" ELSE UNCHANGED <<md1, cs1>>
    /\ UNCHANGED <<st1, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

Enroll2 ==
    /\ st2 # "active" /\ st2' = "active"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, pass2, pst, pmd, paidP, pcert, prevOnce>>

Unenroll2 ==
    /\ st2 = "active" /\ st2' = "inactive"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, pass2, pst, pmd, paidP, pcert, prevOnce>>

EnrollProgAudit ==
    /\ pst # "active" /\ pst' = "active" /\ pmd' = "audit"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, paidP, pcert, prevOnce>>

\* Program purchase: verified program enrollment, active audit r1 upgraded.
BuyProgram ==
    /\ ~paidP /\ paidP' = TRUE
    /\ pst' = "active" /\ pmd' = "verified"
    /\ md1' = IF st1 = "active" /\ md1 = "audit" THEN "verified" ELSE md1
    /\ UNCHANGED <<st1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pcert, prevOnce>>

\* downgrade_program_enrollment_and_verified_runs (program has an audit track).
RefundProgram ==
    /\ paidP /\ paidP' = FALSE
    /\ pmd' = IF pst = "active" /\ pmd = "verified" THEN "audit" ELSE pmd
    /\ IF PaidActive1 /\ ~paidRun THEN /\ md1' = "audit" /\ cs1' = "refunded"
                                  ELSE UNCHANGED <<md1, cs1>>
    /\ UNCHANGED <<st1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pcert, prevOnce>>

(* ------------------------------- grading ------------------------------- *)

EdxSet(v) ==
    /\ edx' = v
    /\ UNCHANGED <<st1, md1, cs1, paidRun, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

\* generate_course_run_certificates for the learner in r1.
Sync1 ==
    /\ st1 # "none"
    /\ LET L2 == IF adm /\ L # "none" THEN L ELSE edx
       IN /\ L' = L2
          /\ IF L2 = "zero"
               THEN cert' = IF cert = "issued" THEN "none" ELSE cert
               ELSE IF cert = "none" /\ L2 = "pass" /\ PaidActive1
                      THEN cert' = "issued"
                      ELSE UNCHANGED cert
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, adm, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

\* Local passing grade on the free run r2 (no certificate for it).
Sync2(b) ==
    /\ st2 # "none" /\ pass2' = b
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pst, pmd, paidP, pcert, prevOnce>>

\* override_user_grade: nonzero grade without force leaves passed False.
Override1(zero, force) ==
    /\ st1 # "none"
    /\ L' = IF zero THEN "zero" ELSE IF force THEN "pass" ELSE "fail"
    /\ adm' = TRUE
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

(* ----------------------------- certificates ---------------------------- *)

Revoke1 ==
    /\ cert = "issued" /\ cert' = "revoked" /\ revOnce' = TRUE
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

Unrevoke1 ==
    /\ cert = "revoked" /\ cert' = "issued" /\ revOnce' = FALSE
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, st2, pass2, pst, pmd, paidP, pcert, prevOnce>>

RevokeP ==
    /\ pcert = "issued" /\ pcert' = "revoked" /\ prevOnce' = TRUE
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP>>

UnrevokeP ==
    /\ pcert = "revoked" /\ pcert' = "issued" /\ prevOnce' = FALSE
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP>>

\* _has_earned_program_cert, for P = {c1, c2}.
Earned ==
    /\ st1 = "active" /\ cs1 = "none" /\ cert = "issued"
    /\ st2 = "active" /\ pass2

\* generate_program_certificate: active verified program enrollment, none existing.
GenProgCert ==
    /\ pcert = "none" /\ pst = "active" /\ pmd = "verified" /\ Earned
    /\ pcert' = "issued"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, prevOnce>>

Next ==
    \/ EnrollAudit1 \/ BuyRun1 \/ Unenroll1 \/ RefundRun1 \/ Enroll2 \/ Unenroll2
    \/ EnrollProgAudit \/ BuyProgram \/ RefundProgram
    \/ \E v \in {"zero", "fail", "pass"} : EdxSet(v)
    \/ Sync1 \/ \E b \in BOOLEAN : Sync2(b)
    \/ \E z, f \in BOOLEAN : Override1(z, f)
    \/ Revoke1 \/ Unrevoke1 \/ RevokeP \/ UnrevokeP \/ GenProgCert

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ st1 \in {"none", "active", "inactive"} /\ md1 \in {"audit", "verified"}
    /\ cs1 \in {"none", "refunded", "unenrolled"} /\ paidRun \in BOOLEAN
    /\ edx \in {"zero", "fail", "pass"} /\ L \in {"none", "zero", "fail", "pass"}
    /\ adm \in BOOLEAN /\ cert \in {"none", "issued", "revoked"} /\ revOnce \in BOOLEAN
    /\ st2 \in {"none", "active", "inactive"} /\ pass2 \in BOOLEAN
    /\ pst \in {"none", "active", "inactive"} /\ pmd \in {"audit", "verified"}
    /\ paidP \in BOOLEAN /\ pcert \in {"none", "issued", "revoked"} /\ prevOnce \in BOOLEAN

\* C1: an issued course certificate belongs to a learner who still holds the
\* verified track in that run (no certificate for a refunded seat).
InvCertImpliesVerified == cert = "issued" => md1 = "verified"

\* C2: an issued course certificate matches a passing local grade.
InvCertMatchesGrade == cert = "issued" => L = "pass"

\* C3: a revoked certificate is never silently replaced by a fresh one.
InvRevokedNotReissued == revOnce => cert # "issued"

\* C4: an issued program certificate is backed by the program's requirements:
\* the c1 certificate is in force and c2 is passed.
InvProgCertBacked == pcert = "issued" => (cert = "issued" /\ pass2)

\* C4b: revoking a course certificate does not propagate: no issued program
\* certificate rests on a revoked course certificate.
InvProgCertNotOnRevokedCourseCert == pcert = "issued" => cert # "revoked"

\* C5: an issued program certificate belongs to a verified program enrollment.
InvProgCertImpliesVerifiedProgram == pcert = "issued" => pmd = "verified"

\* C6: a revoked program certificate is never replaced by a fresh one.
InvProgRevokedNotReissued == prevOnce => pcert # "issued"

\* A1: a revoked certificate is never destroyed by a grade sync.
ActRevokedNotDeleted == [][cert = "revoked" => cert' # "none"]_vars
=============================================================================
