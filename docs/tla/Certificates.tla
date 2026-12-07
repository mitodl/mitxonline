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
(*    downgrade and unenroll code never touches certificates. Revoking a    *)
(*    course certificate re-checks the program certificates that require    *)
(*    the course (revoke_program_certificates_if_requirements_unmet, a      *)
(*    post_save signal): a program certificate whose requirements are no    *)
(*    longer met is revoked.                                                *)
(*  - Refund downgrades the verified r1 enrollment to audit and sets        *)
(*    change_status "refunded" (program refund: unless paid separately).    *)
(*  - generate_course_run_certificates only calls                           *)
(*    process_course_run_grade_certificate (create AND delete) for a run    *)
(*    that is self-paced or whose certificate_available_date has passed,    *)
(*    and get_certificate_grade_eligible_runs stops visiting a run once     *)
(*    that date is more than CERTIFICATE_CREATION_WINDOW_IN_DAYS old.       *)
(*  - A course counts toward a program certificate through ANY run of it:   *)
(*    an active enrollment with change_status NULL plus an unrevoked        *)
(*    certificate in that run (_has_earned_program_cert). Deferral leaves   *)
(*    the old run's enrollment inactive with change_status "deferred".      *)
(*                                                                         *)
(* Switches (all FALSE reproduces the original model):                     *)
(*  HasAvailDate  runs have a certificate_available_date: grade syncs only  *)
(*                touch certificates in the "open" phase, and not at all    *)
(*                once the creation window has "closed".                    *)
(*  SplitSync     the grade sync is two steps: fetch the edX grade, apply   *)
(*                it later (the batch job iterates edX grades lazily).      *)
(*  Elective      the program needs c1 and ANY ONE of c2 and a third free   *)
(*                course c3 (an "any N of M" node).                         *)
(*  HasDeferral   the learner can defer r1 to a second run rB of course c1. *)
(* Un-revoking (Unrevoke1/UnrevokeP) is always modeled. A change of the     *)
(* passing threshold is an edX regrade, i.e. EdxSet.                        *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS HasAvailDate, SplitSync, Elective, HasDeferral

VARIABLES
    st1, md1, cs1, paidRun,   \* r1 enrollment: state, mode, change_status, separate purchase
    edx,                      \* edX's grade for r1: "zero" | "fail" | "pass"
    L, adm,                   \* local r1 grade: "none"|"zero"|"fail"|"pass"; set_by_admin
    cert, revOnce,            \* r1 certificate: "none"|"issued"|"revoked"; revoked at some point
    st2, pass2,               \* r2 enrollment state, locally passing grade
    pst, pmd, paidP,          \* program enrollment state/mode, fulfilled program purchase
    pcert, prevOnce,          \* program certificate, revoked at some point
    ph,                       \* certificate-availability phase: "before" | "open" | "closed"
    snap,                     \* edX grade fetched by a split sync, not yet applied
    st3, pass3,               \* elective course c3 (free run): enrollment state, passing grade
    stB, certB, dfr           \* second run rB of c1: enrollment state, certificate; deferred to it

xv == <<ph, snap, st3, pass3, stB, certB, dfr>>

vars == <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2,
          pst, pmd, paidP, pcert, prevOnce, xv>>

Init ==
    /\ st1 = "none" /\ md1 = "audit" /\ cs1 = "none" /\ paidRun = FALSE
    /\ edx = "zero" /\ L = "none" /\ adm = FALSE
    /\ cert = "none" /\ revOnce = FALSE
    /\ st2 = "none" /\ pass2 = FALSE
    /\ pst = "none" /\ pmd = "audit" /\ paidP = FALSE
    /\ pcert = "none" /\ prevOnce = FALSE
    /\ ph = (IF HasAvailDate THEN "before" ELSE "open")
    /\ snap = "none" /\ st3 = "none" /\ pass3 = FALSE
    /\ stB = "none" /\ certB = "none" /\ dfr = FALSE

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
    /\ ~SplitSync /\ st1 # "none" /\ ph # "closed"
    /\ LET L2 == IF adm /\ L # "none" THEN L ELSE edx
       IN /\ L' = L2
          /\ IF ph # "open"
               THEN UNCHANGED cert                       \* grade saved, certificate step skipped
               ELSE IF L2 = "zero"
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

\* The signal then re-runs _has_earned_program_cert: the program certificate is
\* revoked unless rB's certificate still covers c1.
Revoke1 ==
    /\ cert = "issued" /\ cert' = "revoked" /\ revOnce' = TRUE
    /\ IF pcert = "issued" /\ ~((stB = "active" /\ certB = "issued") /\ C2Done)
         THEN pcert' = "revoked" /\ prevOnce' = TRUE
         ELSE UNCHANGED <<pcert, prevOnce>>
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, st2, pass2, pst, pmd, paidP>>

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
C1Done == \/ (st1 = "active" /\ cs1 = "none" /\ cert = "issued")
          \/ (stB = "active" /\ certB = "issued")
C2Done == \/ (st2 = "active" /\ pass2)
          \/ (Elective /\ st3 = "active" /\ pass3)
Earned == C1Done /\ C2Done

\* generate_program_certificate: active verified program enrollment, none existing.
GenProgCert ==
    /\ pcert = "none" /\ pst = "active" /\ pmd = "verified" /\ Earned
    /\ pcert' = "issued"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, prevOnce>>

OldNext ==
    \/ EnrollAudit1 \/ BuyRun1 \/ Unenroll1 \/ RefundRun1 \/ Enroll2 \/ Unenroll2
    \/ EnrollProgAudit \/ BuyProgram \/ RefundProgram
    \/ \E v \in {"zero", "fail", "pass"} : EdxSet(v)
    \/ Sync1 \/ \E b \in BOOLEAN : Sync2(b)
    \/ \E z, f \in BOOLEAN : Override1(z, f)
    \/ Revoke1 \/ Unrevoke1 \/ RevokeP \/ UnrevokeP \/ GenProgCert

(* ------------------------------ extensions ----------------------------- *)

OV == <<st1, md1, cs1, paidRun, edx, L, adm, cert, revOnce, st2, pass2,
        pst, pmd, paidP, pcert, prevOnce>>

\* The certificate date passes, then the creation window closes.
Tick ==
    /\ HasAvailDate /\ ph # "closed"
    /\ ph' = IF ph = "before" THEN "open" ELSE "closed"
    /\ UNCHANGED <<OV, snap, st3, pass3, stB, certB, dfr>>

\* Split sync, step 1: the batch job reads the learner's grade from edX.
FetchEdx ==
    /\ SplitSync /\ st1 # "none" /\ snap' = edx
    /\ UNCHANGED <<OV, ph, st3, pass3, stB, certB, dfr>>

\* Split sync, step 2: ensure_course_run_grade + process_course_run_grade_certificate
\* with the grade fetched earlier (the enrollment is read now).
ApplySnap ==
    /\ SplitSync /\ snap # "none" /\ st1 # "none" /\ ph # "closed"
    /\ LET L2 == IF adm /\ L # "none" THEN L ELSE snap
       IN /\ L' = L2
          /\ IF ph # "open"
               THEN UNCHANGED cert
               ELSE IF L2 = "zero"
                      THEN cert' = IF cert = "issued" THEN "none" ELSE cert
                      ELSE IF cert = "none" /\ L2 = "pass" /\ PaidActive1
                             THEN cert' = "issued"
                             ELSE UNCHANGED cert
    /\ snap' = "none"
    /\ UNCHANGED <<st1, md1, cs1, paidRun, edx, adm, revOnce, st2, pass2, pst, pmd, paidP,
                   pcert, prevOnce, ph, st3, pass3, stB, certB, dfr>>

Enroll3 ==
    /\ Elective /\ st3 # "active" /\ st3' = "active"
    /\ UNCHANGED <<OV, ph, snap, pass3, stB, certB, dfr>>

Unenroll3 ==
    /\ Elective /\ st3 = "active" /\ st3' = "inactive"
    /\ UNCHANGED <<OV, ph, snap, pass3, stB, certB, dfr>>

Sync3(b) ==
    /\ Elective /\ st3 # "none" /\ pass3' = b
    /\ UNCHANGED <<OV, ph, snap, st3, stB, certB, dfr>>

\* defer_enrollment: the active r1 enrollment is deactivated with change_status
\* "deferred", the payment moves to rB, which is enrolled verified.
DeferToB ==
    /\ HasDeferral /\ st1 = "active" /\ stB = "none"
    /\ st1' = "inactive" /\ cs1' = "deferred" /\ paidRun' = FALSE
    /\ stB' = "active" /\ dfr' = TRUE
    /\ UNCHANGED <<md1, edx, L, adm, cert, revOnce, st2, pass2, pst, pmd, paidP, pcert,
                   prevOnce, ph, snap, st3, pass3, certB>>

\* rB's certificate, issued for a passing learner (rB shares the edX grade).
IssueB ==
    /\ HasDeferral /\ stB = "active" /\ certB = "none" /\ edx = "pass"
    /\ certB' = "issued"
    /\ UNCHANGED <<OV, ph, snap, st3, pass3, stB, dfr>>

Next ==
    \/ (OldNext /\ UNCHANGED xv)
    \/ Tick \/ FetchEdx \/ ApplySnap \/ Enroll3 \/ Unenroll3 \/ (\E b \in BOOLEAN : Sync3(b))
    \/ DeferToB \/ IssueB

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ st1 \in {"none", "active", "inactive"} /\ md1 \in {"audit", "verified"}
    /\ cs1 \in {"none", "refunded", "unenrolled", "deferred"} /\ paidRun \in BOOLEAN
    /\ edx \in {"zero", "fail", "pass"} /\ L \in {"none", "zero", "fail", "pass"}
    /\ adm \in BOOLEAN /\ cert \in {"none", "issued", "revoked"} /\ revOnce \in BOOLEAN
    /\ st2 \in {"none", "active", "inactive"} /\ pass2 \in BOOLEAN
    /\ pst \in {"none", "active", "inactive"} /\ pmd \in {"audit", "verified"}
    /\ paidP \in BOOLEAN /\ pcert \in {"none", "issued", "revoked"} /\ prevOnce \in BOOLEAN
    /\ ph \in {"before", "open", "closed"} /\ snap \in {"none", "zero", "fail", "pass"}
    /\ st3 \in {"none", "active", "inactive"} /\ pass3 \in BOOLEAN
    /\ stB \in {"none", "active", "inactive"} /\ certB \in {"none", "issued"} /\ dfr \in BOOLEAN

\* C1: an issued course certificate belongs to a learner who still holds the
\* verified track in that run (no certificate for a refunded seat).
InvCertImpliesVerified == cert = "issued" => md1 = "verified"

\* C2: an issued course certificate matches a passing local grade.
InvCertMatchesGrade == cert = "issued" => L = "pass"

\* C3: a revoked certificate is never silently replaced by a fresh one.
InvRevokedNotReissued == revOnce => cert # "issued"

\* C4: an issued program certificate is backed by the program's requirements:
\* the c1 certificate is in force and c2 is passed.
InvProgCertBacked ==
    pcert = "issued" =>
        ((cert = "issued" \/ certB = "issued") /\ (pass2 \/ (Elective /\ pass3)))

\* C4b: no issued program certificate rests only on a revoked course
\* certificate. Revoking the course certificate cascades; an admin un-revoking
\* the program certificate afterwards (UnrevokeP) is the one way back.
InvProgCertNotOnRevokedCourseCert == pcert = "issued" => (cert # "revoked" \/ certB = "issued")

\* C5: an issued program certificate belongs to a verified program enrollment.
InvProgCertImpliesVerifiedProgram == pcert = "issued" => pmd = "verified"

\* C6: a revoked program certificate is never replaced by a fresh one.
InvProgRevokedNotReissued == prevOnce => pcert # "issued"

\* A1: a revoked certificate is never destroyed by a grade sync.
ActRevokedNotDeleted == [][cert = "revoked" => cert' # "none"]_vars

\* C7: a learner who is verified and passing, in a run whose certificate window
\* has closed, still has a certificate (a late upgrade or late grade is not
\* silently stranded).
InvLateVerifiedGetsCert ==
    (ph = "closed" /\ L = "pass" /\ PaidActive1) => cert # "none"

\* A2: a certificate is only created while edX still reports a pass (or an admin
\* has set the grade), i.e. never from a stale fetched grade.
ActNoCertFromStaleGrade ==
    [][(cert = "none" /\ cert' = "issued") => (edx = "pass" \/ adm)]_vars

\* C8: a learner who earned the c1 certificate and then defers does not lose that
\* progress toward the program certificate.
InvDeferralKeepsProgramEligibility ==
    (dfr /\ cert = "issued" /\ pass2 /\ st2 = "active" /\ pst = "active"
         /\ pmd = "verified" /\ pcert = "none") => Earned
=============================================================================
