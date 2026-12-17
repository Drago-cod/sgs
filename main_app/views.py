import json
import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone

from .EmailBackend import EmailBackend
from .middleware import get_user_home_url
from .models import (
    AIAttendanceNotification,
    AssignmentComment,
    AssignmentSubmission,
    Attendance,
    AttendanceAnomaly,
    AttendanceAuditEvent,
    AttendanceReport,
    CustomUser,
    Examination,
    FeedbackStaff,
    FeedbackStudent,
    LeaveReportStaff,
    LeaveReportStudent,
    LessonAttendanceSession,
    NotificationStaff,
    NotificationStudent,
    ReceptionAttendanceLog,
    Session,
    Staff,
    Student,
    StudentMessage,
    StudentWelfareRecord,
    Subject,
    TeacherAttendance,
    TeacherPerformanceFeedback,
    TimetableEntry,
)
from .ai_attendance import TEACHER_LATE_CUTOFF, analyze_teacher_attendance
from .notifications import get_user_notifications
from .attendance_audit import dataset_from_request_body, evaluate_attendance_dataset
from django.utils.dateparse import parse_date

# Create your views here.


def login_page(request):
    if request.user.is_authenticated:
        target = get_user_home_url(request.user)
        if target != reverse('login_page'):
            return redirect(target)
        logout(request)
    return render(request, 'main_app/login.html')


def doLogin(request, **kwargs):
    if request.method != 'POST':
        return HttpResponse("<h4>Denied</h4>")
    else:
        email = (request.POST.get('email') or '').strip()
        password = request.POST.get('password') or ''
        user = authenticate(request, username=email, password=password)
        if user is not None:
            login(request, user)
            return redirect(get_user_home_url(user))
        else:
            messages.error(request, "Invalid details")
            return redirect("/")


def logout_user(request):
    if request.user is not None:
        logout(request)
    return redirect("/")


def public_attendance_checkin(request, code=""):
    """
    Standalone Student Attendance Check-In Dashboard for shared links & QR scans.
    Never shows or redirects to the Teacher/Admin/DOS dashboard.
    """
    raw_code = (
        code
        or request.POST.get("code")
        or request.GET.get("code")
        or ""
    ).strip()
    if "code=" in raw_code:
        raw_code = raw_code.split("code=", 1)[1].split("&", 1)[0]
    clean_code = raw_code.strip().upper()

    if request.GET.get("switch_student") == "1" and request.user.is_authenticated:
        logout(request)
        target = reverse("public_attendance_checkin")
        if clean_code:
            target = f"{target}?code={clean_code}"
        return redirect(target)

    # Identify if the active session is already a Student ('3')
    is_logged_in_student = bool(
        request.user.is_authenticated and str(getattr(request.user, "user_type", "")) == "3"
    )
    active_student = (
        Student.objects.select_related("admin", "course").filter(admin=request.user).first()
        if is_logged_in_student
        else None
    )

    lesson = None
    if clean_code:
        lesson = LessonAttendanceSession.objects.filter(code__iexact=clean_code).select_related(
            "subject", "course", "teacher__admin", "session", "attendance"
        ).first()
        if lesson and lesson.is_active and timezone.now() > lesson.expires_at:
            lesson.finalize_and_send_to_dos()

    checked_in_confirmation = None
    error_message = None

    if request.method == "POST":
        if not clean_code:
            error_message = "Please enter or scan the class attendance code."
        elif not lesson:
            error_message = f"Attendance code '{clean_code}' was not found. Please check with your teacher."
        else:
            # Resolve the Student account taking attendance
            target_student = active_student
            if not target_student:
                email = (request.POST.get("email") or "").strip().lower()
                password = request.POST.get("password") or ""
                if not email or not password:
                    error_message = "Please enter your Student Email and Password to verify your identity and mark attendance."
                else:
                    auth_user = authenticate(request, username=email, password=password)
                    if auth_user is None:
                        error_message = "Invalid student email or password. Please try again."
                    elif str(getattr(auth_user, "user_type", "")) != "3":
                        error_message = "Only Student accounts can mark class attendance using this check-in link."
                    else:
                        # Switch session cleanly to this Student (prevents any access to teacher session)
                        if request.user.is_authenticated and request.user.id != auth_user.id:
                            logout(request)
                        login(request, auth_user)
                        is_logged_in_student = True
                        target_student, _ = Student.objects.get_or_create(admin=auth_user)
                        active_student = target_student

            if not error_message and target_student:
                if target_student.course_id != lesson.course_id:
                    error_message = (
                        f"This attendance code is for {lesson.course.name} ({lesson.subject.name}). "
                        f"Your registered class is {target_student.course.name if target_student.course else 'Unassigned'}."
                    )
                elif not lesson.is_accepting_checkins:
                    error_message = (
                        f"Attendance code '{lesson.code}' has expired or been closed by the teacher."
                    )
                else:
                    report, created = AttendanceReport.objects.get_or_create(
                        attendance=lesson.attendance,
                        student=target_student,
                        defaults={"status": True, "attendance_status": "PRESENT"},
                    )
                    already_marked = (
                        not created and report.attendance_status in ("PRESENT", "TARDY")
                    )
                    if not already_marked:
                        report.status = True
                        report.attendance_status = "PRESENT"
                        report.save(update_fields=["status", "attendance_status", "updated_at"])

                    lesson.refresh_counts(save=False)
                    if not lesson.sent_to_dos_at:
                        lesson.sent_to_dos_at = timezone.now()
                    if lesson.total_students > 0 and lesson.attended_count >= lesson.total_students:
                        lesson.report_status = "SUBMITTED_TO_DOS"
                        lesson.is_active = False
                        lesson.closed_at = timezone.now()
                    lesson.save(
                        update_fields=[
                            "total_students",
                            "attended_count",
                            "missed_count",
                            "sent_to_dos_at",
                            "report_status",
                            "is_active",
                            "closed_at",
                            "updated_at",
                        ]
                    )
                    checked_in_confirmation = {
                        "student_name": target_student.admin.get_full_name(),
                        "course_name": lesson.course.name,
                        "subject_name": lesson.subject.name,
                        "teacher_name": lesson.teacher.admin.get_full_name(),
                        "lesson_topic": lesson.lesson_topic,
                        "already_marked": already_marked,
                        "timestamp": timezone.localtime(timezone.now()),
                    }

    already_checked_in = False
    if lesson and active_student and not checked_in_confirmation:
        already_checked_in = AttendanceReport.objects.filter(
            attendance=lesson.attendance,
            student=active_student,
            attendance_status__in=("PRESENT", "TARDY"),
        ).exists()

    context = {
        "code": clean_code,
        "lesson": lesson,
        "is_logged_in_student": is_logged_in_student,
        "active_student": active_student,
        "already_checked_in": already_checked_in,
        "checked_in_confirmation": checked_in_confirmation,
        "error_message": error_message,
    }
    return render(request, "main_app/public_attendance_checkin.html", context)


RECEPTION_ELIGIBLE_ROLES = ("2", "6", "4", "5")


def _resolve_reception_user_by_query(query_str):
    """Resolve an eligible Staff/DOS/Bursar user by typed email or full/partial name."""
    q = (query_str or "").strip()
    if not q:
        return None, None
    # Strip trailing role annotation if user typed/pasted "John Doe (Subject Teacher)"
    clean_q = q.split("(", 1)[0].strip().lower()
    qs = CustomUser.objects.filter(user_type__in=RECEPTION_ELIGIBLE_ROLES)

    # 1. Exact email match
    by_email = qs.filter(email__iexact=clean_q).first()
    if by_email:
        return by_email, None

    # 2. Exact full-name match (case-insensitive)
    exact_matches = []
    partial_matches = []
    for u in qs:
        full_lower = (u.get_full_name() or "").strip().lower()
        if full_lower == clean_q:
            exact_matches.append(u)
        elif clean_q in full_lower or clean_q in (u.email or "").lower():
            partial_matches.append(u)

    if len(exact_matches) == 1:
        return exact_matches[0], None
    if len(exact_matches) > 1:
        return None, "Multiple staff match that name. Please select your exact name from the dropdown."
    if len(partial_matches) == 1:
        return partial_matches[0], None
    if len(partial_matches) > 1:
        return None, "Multiple staff match your search. Please select your exact name from the suggestions."
    return None, f"No Staff, DOS, or Bursar found matching '{q}'."


def reception_attendance_kiosk(request):
    """
    Digital Reception Attendance Desk replacing the physical paper sign-in/out book.
    - Teaching Staff ('2', '6'): check-in & check-out sent to BOTH Admin and DOS (+ synced to TeacherAttendance).
    - DOS ('4') & Bursar ('5'): check-in & check-out sent to Admin ONLY.
    """
    today = timezone.localdate()
    is_admin_desk = bool(
        request.user.is_authenticated and str(getattr(request.user, "user_type", "")) == "1"
    )
    eligible_users = list(
        CustomUser.objects.filter(user_type__in=RECEPTION_ELIGIBLE_ROLES).order_by(
            "first_name", "last_name", "third_name"
        )
    )

    feedback_success = None
    feedback_error = None

    if request.method == "POST":
        action = (request.POST.get("action") or "check_in").strip().lower()
        notes = (request.POST.get("notes") or "").strip()[:255]
        mode = (request.POST.get("mode") or "self").strip().lower()
        staff_query = (request.POST.get("staff_query") or "").strip()
        user_id = (request.POST.get("user_id") or "").strip()
        target_user = None

        if mode == "desk" and is_admin_desk:
            if user_id.isdigit():
                target_user = CustomUser.objects.filter(
                    id=int(user_id), user_type__in=RECEPTION_ELIGIBLE_ROLES
                ).first()
            elif staff_query:
                target_user, feedback_error = _resolve_reception_user_by_query(staff_query)
            if not target_user and not feedback_error:
                feedback_error = "Please type or select a valid Staff, DOS, or Bursar name."
        else:
            email = (request.POST.get("email") or "").strip().lower()
            password = request.POST.get("password") or ""

            if not email and user_id.isdigit():
                picked = CustomUser.objects.filter(
                    id=int(user_id), user_type__in=RECEPTION_ELIGIBLE_ROLES
                ).first()
                if picked:
                    email = picked.email.lower()
            elif not email and staff_query:
                picked, resolve_err = _resolve_reception_user_by_query(staff_query)
                if picked:
                    email = picked.email.lower()
                elif resolve_err:
                    feedback_error = resolve_err

            if not feedback_error:
                if not email or not password:
                    feedback_error = "Please type or select your name and enter your password to sign in/out."
                else:
                    auth_user = authenticate(request, username=email, password=password)
                    if auth_user is None:
                        feedback_error = "Invalid credentials. Please verify your name/email and password."
                    elif str(getattr(auth_user, "user_type", "")) not in RECEPTION_ELIGIBLE_ROLES:
                        feedback_error = "The reception register is for Teaching Staff, DOS, and Bursar only."
                    else:
                        target_user = auth_user

        if not feedback_error and target_user:
            role_code = str(target_user.user_type)
            now_local = timezone.localtime(timezone.now())
            current_time = now_local.time().replace(microsecond=0)
            is_teaching_staff = role_code in ("2", "6")
            sent_to_dos = is_teaching_staff  # Teaching Staff -> Admin & DOS; DOS & Bursar -> Admin ONLY

            log, created = ReceptionAttendanceLog.objects.get_or_create(
                user=target_user,
                date=today,
                defaults={
                    "role_snapshot": role_code,
                    "sent_to_admin": True,
                    "sent_to_dos": sent_to_dos,
                    "recorded_by": request.user if is_admin_desk else target_user,
                },
            )

            if action == "check_in":
                if log.check_in_time:
                    feedback_error = (
                        f"{target_user.get_full_name()} already checked in today at "
                        f"{log.check_in_time.strftime('%H:%M')}."
                    )
                else:
                    status = "LATE" if current_time > TEACHER_LATE_CUTOFF else "ON_TIME"
                    log.role_snapshot = role_code
                    log.check_in_time = current_time
                    log.status = status
                    if notes:
                        log.notes = notes
                    log.sent_to_admin = True
                    log.sent_to_dos = sent_to_dos
                    log.recorded_by = request.user if is_admin_desk else target_user
                    log.save()

                    if is_teaching_staff:
                        staff_obj = Staff.objects.filter(admin=target_user).first()
                        if staff_obj:
                            TeacherAttendance.objects.update_or_create(
                                staff=staff_obj,
                                date=today,
                                defaults={
                                    "status": "LATE" if status == "LATE" else "PRESENT",
                                    "check_in_time": current_time,
                                    "source": "SELF_CHECKIN",
                                    "notes": notes or "Checked in at Reception Desk",
                                },
                            )
                            analyze_teacher_attendance(
                                staff_obj, reference_date=today, create_alerts=True
                            )

                    routed_to = "Admin & DOS" if sent_to_dos else "Admin"
                    feedback_success = (
                        f"Check-In recorded for {target_user.get_full_name()} "
                        f"({target_user.get_user_type_display()}) at {current_time.strftime('%H:%M')} "
                        f"[{log.get_status_display()}]. Report sent to {routed_to}."
                    )

            elif action == "check_out":
                if not log.check_in_time:
                    feedback_error = (
                        f"{target_user.get_full_name()} has not checked in yet today. "
                        f"Please Check In first before Checking Out."
                    )
                elif log.check_out_time:
                    feedback_error = (
                        f"{target_user.get_full_name()} already checked out today at "
                        f"{log.check_out_time.strftime('%H:%M')}."
                    )
                else:
                    log.check_out_time = current_time
                    if notes:
                        log.notes = f"{log.notes} | Out: {notes}".strip(" |")
                    log.sent_to_admin = True
                    log.sent_to_dos = sent_to_dos
                    log.save(
                        update_fields=[
                            "check_out_time",
                            "notes",
                            "sent_to_admin",
                            "sent_to_dos",
                            "updated_at",
                        ]
                    )

                    if is_teaching_staff:
                        staff_obj = Staff.objects.filter(admin=target_user).first()
                        if staff_obj:
                            TeacherAttendance.objects.filter(
                                staff=staff_obj, date=today
                            ).update(check_out_time=current_time)

                    routed_to = "Admin & DOS" if sent_to_dos else "Admin"
                    feedback_success = (
                        f"Check-Out recorded for {target_user.get_full_name()} "
                        f"({target_user.get_user_type_display()}) at {current_time.strftime('%H:%M')} "
                        f"(Duration: {log.duration_display}). Report sent to {routed_to}."
                    )
            else:
                feedback_error = "Invalid reception action."

    today_logs = list(
        ReceptionAttendanceLog.objects.filter(date=today).select_related("user")
    )
    checked_in_count = sum(1 for l in today_logs if l.check_in_time)
    checked_out_count = sum(1 for l in today_logs if l.check_out_time)
    on_campus_count = max(0, checked_in_count - checked_out_count)
    late_count = sum(1 for l in today_logs if l.status == "LATE")

    context = {
        "today": today,
        "eligible_users": eligible_users,
        "today_logs": today_logs,
        "is_admin_desk": is_admin_desk,
        "checked_in_count": checked_in_count,
        "checked_out_count": checked_out_count,
        "on_campus_count": on_campus_count,
        "late_count": late_count,
        "late_cutoff": TEACHER_LATE_CUTOFF.strftime("%H:%M"),
        "feedback_success": feedback_success,
        "feedback_error": feedback_error,
    }
    return render(request, "main_app/reception_attendance_kiosk.html", context)


def reception_ai_chat(request):
    """
    Real-time interactive AI Reception Assistant for JASS Staff, DOS, and Bursar.
    Answers live reception status, staff check-in/out inquiries, today's teaching timetable,
    school policies, and assists staff with 1-click form pre-fill.
    """
    if request.method != "POST":
        return JsonResponse({"error": "POST required."}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, TypeError):
        payload = {}

    message = (payload.get("message") or "").strip()
    selected_user_id = str(payload.get("selected_user_id") or "").strip()
    if not message:
        return JsonResponse({"error": "Please enter a message."}, status=400)

    q = message.lower()
    today = timezone.localdate()
    now_local = timezone.localtime(timezone.now())
    hr = now_local.hour
    greeting_word = "Good morning" if hr < 12 else ("Good afternoon" if hr < 17 else "Good evening")

    # Gather live today's reception stats
    today_logs = list(
        ReceptionAttendanceLog.objects.filter(date=today).select_related("user")
    )
    checked_in = [r for r in today_logs if r.check_in_time]
    checked_out = [r for r in today_logs if r.check_out_time]
    on_campus = [r for r in today_logs if r.check_in_time and not r.check_out_time]
    late_logs = [r for r in today_logs if r.status == "LATE"]

    # Detect if a specific eligible staff/DOS/Bursar was mentioned or currently selected
    eligible_users = list(
        CustomUser.objects.filter(user_type__in=RECEPTION_ELIGIBLE_ROLES).order_by(
            "first_name", "last_name", "third_name"
        )
    )
    mentioned_user = None
    for u in eligible_users:
        full_name = (u.get_full_name() or "").strip()
        first = (u.first_name or "").strip().lower()
        last = (u.last_name or "").strip().lower()
        if full_name and full_name.lower() in q:
            mentioned_user = u
            break
        if len(first) >= 3 and first in q:
            mentioned_user = u
            break
        if len(last) >= 3 and last in q:
            mentioned_user = u
            break

    if not mentioned_user and selected_user_id.isdigit():
        mentioned_user = next((u for u in eligible_users if str(u.id) == selected_user_id), None)

    prefill_user = None
    if mentioned_user:
        prefill_user = {
            "id": str(mentioned_user.id),
            "name": mentioned_user.get_full_name(),
            "role": mentioned_user.get_user_type_display(),
        }

    weekday_map = {0: "MON", 1: "TUE", 2: "WED", 3: "THU", 4: "FRI", 5: "SAT", 6: "SUN"}
    today_day_code = weekday_map.get(today.weekday(), "MON")

    suggestions = [
        "Who is on campus right now?",
        "What is the punctuality cutoff?",
        "How do I check in or out?",
        "Where are reception logs sent?",
    ]

    # Route conversational intents using real live data
    cleaned_q = q.strip(" !.?,")
    if (
        cleaned_q in ("hi", "hello", "hey", "greetings")
        or (any(k in q for k in ("hello", "hi ", "hey", "good morning", "good afternoon", "good evening", "how are you")) and len(q.split()) <= 6)
    ):
        name_part = f", {mentioned_user.first_name}" if mentioned_user else ""
        reply = (
            f"{greeting_word}{name_part}! Welcome to Juba Adventist Secondary School Reception. "
            f"Right now it is {now_local.strftime('%H:%M')} — {len(on_campus)} staff member(s) are currently on campus "
            f"out of {len(checked_in)} checked in today. How may I assist you with check-in, check-out, or today's schedule?"
        )
        suggestions = ["Help me check in", "Who is on campus now?", "My classes today", "Punctuality cutoff time"]

    elif any(k in q for k in ("thank", "thanks", "appreciate", "goodbye", "bye", "have a great", "have a nice")):
        name_part = f", {mentioned_user.first_name}" if mentioned_user else ""
        reply = (
            f"You're very welcome{name_part}! Wishing you a productive and wonderful day at Juba Adventist Secondary School. "
            f"I'm right here at the reception desk whenever you need assistance."
        )
        suggestions = ["Who is on campus now?", "Help me check out", "My classes today"]

    elif any(k in q for k in ("cutoff", "punctuality", "what time", "deadline", "marked late")):
        reply = (
            f"The official staff punctuality cutoff is {TEACHER_LATE_CUTOFF.strftime('%H:%M')}. "
            f"Check-ins at or before {TEACHER_LATE_CUTOFF.strftime('%H:%M')} are marked 'On Time', "
            f"while arrivals after {TEACHER_LATE_CUTOFF.strftime('%H:%M')} are flagged 'Late' and synced to the AI Attendance Tracker."
        )
        suggestions = ["Who is on campus now?", "Where are reception logs sent?", "How do I apply for leave?"]

    elif any(k in q for k in ("on campus", "who is in", "who has checked in", "how many staff", "attendance today", "summary", "present today", "who is late", "late arrivals")):
        if checked_in:
            on_campus_names = ", ".join(r.user.get_full_name() for r in on_campus[:8]) or "None right now"
            late_note = f" Late arrivals: {len(late_logs)}." if late_logs else " Zero late arrivals today!"
            reply = (
                f"Live Reception Summary for {today.strftime('%b %d, %Y')}:\n"
                f"• Checked in today: {len(checked_in)}\n"
                f"• Currently on campus: {len(on_campus)} ({on_campus_names})\n"
                f"• Checked out: {len(checked_out)}\n"
                f"• Punctuality:{late_note}"
            )
        else:
            reply = (
                f"No staff members have checked in at reception yet today ({today.strftime('%b %d, %Y')}). "
                f"The punctuality cutoff is {TEACHER_LATE_CUTOFF.strftime('%H:%M')}. You can be the first to sign in!"
            )
        suggestions = ["Help me check in", "Where are logs sent?", "School contact info"]

    elif any(k in q for k in ("schedule", "timetable", "class today", "classes today", "lessons today", "teaching today")):
        if mentioned_user and str(mentioned_user.user_type) in ("2", "6"):
            staff_obj = Staff.objects.filter(admin=mentioned_user).first()
            slots = list(
                TimetableEntry.objects.filter(
                    subject__staff=staff_obj, day_of_week=today_day_code
                ).select_related("subject", "course").order_by("start_time")
            ) if staff_obj else []
            if slots:
                lines = [
                    f"• {s.start_time.strftime('%H:%M')}–{s.end_time.strftime('%H:%M')}: {s.subject.name} ({s.course.name})"
                    + (f" — Room {s.room}" if s.room else "")
                    for s in slots
                ]
                reply = f"Here is {mentioned_user.get_full_name()}'s timetable for today ({today.strftime('%A')}):\n" + "\n".join(lines)
            else:
                all_subjects = list(Subject.objects.filter(staff=staff_obj).select_related("course")) if staff_obj else []
                subj_str = ", ".join(f"{s.name} ({s.course.name})" for s in all_subjects[:5]) or "no assigned subjects yet"
                reply = (
                    f"{mentioned_user.get_full_name()} has no timetable slots scheduled specifically for {today.strftime('%A')}. "
                    f"Assigned subjects: {subj_str}."
                )
        else:
            reply = (
                "Tell me your name (or select yourself in the Check-In form on the left) and ask "
                "'What are my classes today?' — I'll pull up your exact timetable for today!"
            )
        suggestions = ["Check my arrival status", "How to take class QR attendance?", "Who is on campus now?"]

    elif any(k in q for k in ("my status", "arrival status", "checked in", "did i check", "has ", "status for")) and mentioned_user:
        rec = next((r for r in today_logs if r.user_id == mentioned_user.id), None)
        if rec and rec.check_in_time:
            in_t = rec.check_in_time.strftime("%H:%M")
            if rec.check_out_time:
                reply = (
                    f"{mentioned_user.get_full_name()} ({mentioned_user.get_user_type_display()}) checked in at {in_t} "
                    f"({rec.get_status_display()}) and checked out at {rec.check_out_time.strftime('%H:%M')} "
                    f"(Total duration: {rec.duration_display})."
                )
            else:
                reply = (
                    f"{mentioned_user.get_full_name()} ({mentioned_user.get_user_type_display()}) checked in today at {in_t} "
                    f"({rec.get_status_display()}) and is currently on campus. Ready to check out when your shift ends!"
                )
        else:
            reply = (
                f"{mentioned_user.get_full_name()} has not checked in at reception yet today. "
                f"I've selected {mentioned_user.get_full_name()} in the form on the left — just enter your password and click Check In!"
            )
        suggestions = ["My classes today", "Who is on campus now?", "Where are reception logs sent?"]

    elif any(k in q for k in ("help me check", "i am ", "i'm ", "sign in", "check in", "check out", "sign out")):
        if mentioned_user:
            rec = next((r for r in today_logs if r.user_id == mentioned_user.id), None)
            if rec and rec.check_in_time and not rec.check_out_time:
                reply = (
                    f"Welcome back, {mentioned_user.get_full_name()}! You checked in at {rec.check_in_time.strftime('%H:%M')}. "
                    f"I've selected your name in the form — enter your password and click 'Check Out' to log your departure."
                )
            else:
                reply = (
                    f"{greeting_word}, {mentioned_user.get_full_name()}! I've selected your name in the reception form on the left. "
                    f"Simply enter your password and tap 'Check In' — your timestamp will be recorded instantly."
                )
        else:
            reply = (
                "Checking in or out takes 5 seconds:\n"
                "1. Start typing your name in 'Type Your Name or Email' (or pick from the dropdown).\n"
                "2. Enter your account password to verify your identity.\n"
                "3. Tap green 'Check In' on arrival or navy 'Check Out' when leaving."
            )
        suggestions = ["Who is on campus now?", "Punctuality cutoff time", "Where are reception logs sent?"]

    elif any(k in q for k in ("cutoff", "late", "punctuality", "what time", "deadline")):
        reply = (
            f"The official staff punctuality cutoff is {TEACHER_LATE_CUTOFF.strftime('%H:%M')}. "
            f"Check-ins at or before {TEACHER_LATE_CUTOFF.strftime('%H:%M')} are marked 'On Time', "
            f"while arrivals after {TEACHER_LATE_CUTOFF.strftime('%H:%M')} are flagged 'Late' and synced to the AI Attendance Tracker."
        )
        suggestions = ["Who is on campus now?", "Where are reception logs sent?", "How do I apply for leave?"]

    elif any(k in q for k in ("where", "sent", "report", "who sees", "dos", "admin", "bursar")):
        reply = (
            "Reception sign-in & sign-out records are automatically routed by role:\n"
            "• Teaching Staff (Subject & Class Teachers) → Sent to BOTH Principal/Admin and Director of Studies (DOS), and synced to Teacher Attendance.\n"
            "• Director of Studies (DOS) & Bursar / Accountant → Sent directly to Principal/Admin only."
        )
        suggestions = ["Who is on campus now?", "Punctuality cutoff time", "How to take class QR attendance?"]

    elif any(k in q for k in ("qr", "student attendance", "class code", "lesson report")):
        reply = (
            "To take student attendance in class:\n"
            "1. Log into your Teacher Portal and open 'Take Attendance'.\n"
            "2. Select your Subject & Term, type the Lesson Taught, and click 'Generate Code & Share with Class'.\n"
            "3. Students scan the QR code or open the shared link to mark attendance.\n"
            "4. Close attendance to send the report to DOS, who forwards specific teacher reports to Admin."
        )
        suggestions = ["How do I check in?", "Who is on campus now?"]

    elif any(k in q for k in ("leave", "absent", "sick", "permission", "off duty")):
        reply = (
            "To request staff leave, sign in via 'Portal Login' and open 'Apply for Leave' in your sidebar. "
            "All staff leave requests are routed directly to Principal/Admin for approval."
        )
        suggestions = ["Who is on campus now?", "Where are reception logs sent?"]

    elif any(k in q for k in ("school", "address", "phone", "contact", "location", "jass")):
        reply = (
            "Juba Adventist Secondary School (JASS)\n"
            "• Location: Seventh-day Round About, Juba, South Sudan\n"
            "• Phone: +211 923 580 078\n"
            "• Digital Reception Desk is active 24/7 for verified staff check-in & check-out."
        )
        suggestions = ["Who is on campus now?", "Help me check in"]

    elif mentioned_user and len(q.split()) <= 5:
        rec = next((r for r in today_logs if r.user_id == mentioned_user.id), None)
        if rec and rec.check_in_time and not rec.check_out_time:
            reply = (
                f"{greeting_word}, {mentioned_user.get_full_name()}! You checked in today at {rec.check_in_time.strftime('%H:%M')} "
                f"({rec.get_status_display()}) and are currently on campus. I've selected your name in the reception form on the left "
                f"if you're ready to check out — or ask me for your classes today!"
            )
            suggestions = ["What are my classes today?", "Who is on campus right now?", "Help me check out"]
        elif rec and rec.check_in_time and rec.check_out_time:
            reply = (
                f"{greeting_word}, {mentioned_user.get_full_name()}! Today you checked in at {rec.check_in_time.strftime('%H:%M')} "
                f"and checked out at {rec.check_out_time.strftime('%H:%M')} (Duration: {rec.duration_display}). "
                f"I've selected you in the form on the left. How else can I assist you?"
            )
            suggestions = ["What are my classes today?", "Who is on campus right now?", "Where are reception logs sent?"]
        else:
            reply = (
                f"{greeting_word}, {mentioned_user.get_full_name()}! Welcome to JASS Reception. "
                f"I've selected your name in the Check-In form on the left — just enter your password and click 'Check In'!"
            )
            suggestions = ["What are my classes today?", "Who is on campus right now?", "Punctuality cutoff time"]

    else:
        name_hint = f" ({mentioned_user.get_full_name()} selected)" if mentioned_user else ""
        reply = (
            f"I'm your JASS AI Reception Assistant{name_hint}! I can help you in real time with:\n"
            f"• Live campus status ({len(on_campus)} staff currently on campus today)\n"
            f"• Checking your arrival/departure status & pre-filling your Check-In form\n"
            f"• Looking up your teaching timetable for today\n"
            f"• Explaining punctuality cutoffs ({TEACHER_LATE_CUTOFF.strftime('%H:%M')}), leave requests, and QR class attendance.\n"
            f"Try asking: 'Who is on campus now?' or 'Help me check in, I am [Your Name]'."
        )

    return JsonResponse({
        "reply": reply,
        "timestamp": now_local.strftime("%H:%M"),
        "prefill_user": prefill_user,
        "suggestions": suggestions,
        "live_stats": {
            "checked_in": len(checked_in),
            "on_campus": len(on_campus),
            "checked_out": len(checked_out),
            "late": len(late_logs),
        },
    })


@login_required
def evaluate_attendance_audit(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST is required."}, status=405)
    if request.user.user_type != "1":
        return JsonResponse({"error": "Administrator access is required."}, status=403)
    dataset = dataset_from_request_body(request.body)
    if dataset is None:
        return JsonResponse({"error": "Attendance dataset is invalid."}, status=400)
    result = evaluate_attendance_dataset(dataset)
    student_data = dataset["student"]
    student_id = student_data.get("id")
    audit_date = parse_date(dataset["date"])
    if result["anomaly_detected"] and audit_date:
        student = Student.objects.filter(admin_id=student_id).first()
        if student:
            period_key = result["flagged_period"] or 0
            anomaly, created = AttendanceAnomaly.objects.get_or_create(
                student=student,
                date=audit_date,
                flagged_period=period_key,
                defaults={
                    "flag_type": result["flag_type"],
                    "confidence_score": result["confidence_score"],
                    "summary": result["summary"],
                    "source_records": dataset["period_records"],
                },
            )
            if created:
                AttendanceAuditEvent.objects.create(
                    anomaly=anomaly,
                    event_type="DETECTED",
                    actor=request.user,
                    details={
                        "flag_type": result["flag_type"],
                        "confidence_score": result["confidence_score"],
                        "source_records": dataset["period_records"],
                    },
                )
    return JsonResponse(result)


@csrf_exempt
def get_attendance(request):
    subject_id = request.POST.get('subject')
    session_id = request.POST.get('session')
    try:
        subject = get_object_or_404(Subject, id=subject_id)
        session = get_object_or_404(Session, id=session_id)
        attendance = Attendance.objects.filter(subject=subject, session=session)
        attendance_list = []
        for attd in attendance:
            data = {
                    "id": attd.id,
                    "attendance_date": str(attd.date),
                    "session": attd.session.id
                    }
            attendance_list.append(data)
        return JsonResponse(json.dumps(attendance_list), safe=False)
    except Exception:
        return JsonResponse(json.dumps([]), safe=False, status=400)


def showFirebaseJS(request):
    data = """
    // Give the service worker access to Firebase Messaging.
// Note that you can only use Firebase Messaging here, other Firebase libraries
// are not available in the service worker.
importScripts('https://www.gstatic.com/firebasejs/7.22.1/firebase-app.js');
importScripts('https://www.gstatic.com/firebasejs/7.22.1/firebase-messaging.js');

// Initialize the Firebase app in the service worker by passing in
// your app's Firebase config object.
// https://firebase.google.com/docs/web/setup#config-object
firebase.initializeApp({
    apiKey: "AIzaSyBarDWWHTfTMSrtc5Lj3Cdw5dEvjAkFwtM",
    authDomain: "sms-with-django.firebaseapp.com",
    databaseURL: "https://sms-with-django.firebaseio.com",
    projectId: "sms-with-django",
    storageBucket: "sms-with-django.appspot.com",
    messagingSenderId: "945324593139",
    appId: "1:945324593139:web:03fa99a8854bbd38420c86",
    measurementId: "G-2F2RXTL9GT"
});

// Retrieve an instance of Firebase Messaging so that it can handle background
// messages.
const messaging = firebase.messaging();
messaging.setBackgroundMessageHandler(function (payload) {
    const notification = JSON.parse(payload);
    const notificationOption = {
        body: notification.body,
        icon: notification.icon
    }
    return self.registration.showNotification(payload.notification.title, notificationOption);
});
    """
    return HttpResponse(data, content_type='application/javascript')


@login_required
def notification_center(request):
    """Unified actionable Notification Center for all 6 user roles."""
    filter_mode = request.GET.get("filter", "all").lower()
    notifications = get_user_notifications(request.user, limit=50)
    unread_count = sum(1 for n in notifications if n["is_unread"])
    action_count = sum(1 for n in notifications if n["needs_action"])

    if filter_mode == "unread":
        filtered = [n for n in notifications if n["is_unread"]]
    elif filter_mode == "action":
        filtered = [n for n in notifications if n["needs_action"]]
    else:
        filtered = notifications

    context = {
        "page_title": "Notification Center",
        "notifications": filtered,
        "total_count": len(notifications),
        "unread_count": unread_count,
        "action_count": action_count,
        "filter_mode": filter_mode,
        "exam_statuses": Examination.STATUS_CHOICES,
        "welfare_statuses": StudentWelfareRecord.STATUS_CHOICES,
    }
    return render(request, "main_app/notification_center.html", context)


@login_required
@require_POST
def notification_quick_respond(request):
    """Handle 1-click inline responses directly from the Notification Center."""
    action = request.POST.get("action", "").strip()
    item_id = request.POST.get("item_id")
    role = str(getattr(request.user, "user_type", ""))
    next_url = request.POST.get("next") or reverse("notification_center")

    if action == "mark_all_read":
        if role == "1":
            AIAttendanceNotification.objects.filter(
                is_read=False, target_type="TEACHER"
            ).update(is_read=True)
        elif role == "4":
            AIAttendanceNotification.objects.filter(
                is_read=False, target_type="STUDENT"
            ).update(is_read=True)
        elif role in ("2", "6"):
            staff = Staff.objects.filter(admin=request.user).first()
            if staff:
                NotificationStaff.objects.filter(staff=staff, is_read=False).update(is_read=True)
                AssignmentComment.objects.filter(
                    assignment__staff=staff, submission__isnull=False, is_read_by_recipient=False
                ).exclude(author=request.user).update(is_read_by_recipient=True)
        elif role == "3":
            student = Student.objects.filter(admin=request.user).first()
            if student:
                NotificationStudent.objects.filter(student=student, is_read=False).update(is_read=True)
                AssignmentComment.objects.filter(
                    submission__student=student, is_read_by_recipient=False
                ).exclude(author=request.user).update(is_read_by_recipient=True)
        StudentMessage.objects.filter(receiver=request.user, is_read=False).update(is_read=True)
        messages.success(request, "All unread notifications marked as read.")
        return redirect(next_url)

    if action == "read_ai_alert" and role in ("1", "4"):
        expected_target = "TEACHER" if role == "1" else "STUDENT"
        alert = get_object_or_404(AIAttendanceNotification, id=item_id, target_type=expected_target)
        alert.is_read = True
        alert.save(update_fields=["is_read", "updated_at"])
        messages.success(request, f"Marked alert as read: {alert.title}")

    elif action == "resolve_ai_alert" and role in ("1", "4"):
        expected_target = "TEACHER" if role == "1" else "STUDENT"
        alert = get_object_or_404(AIAttendanceNotification, id=item_id, target_type=expected_target)
        alert.is_read = True
        alert.is_resolved = True
        alert.resolved_by = request.user
        alert.resolved_at = timezone.now()
        alert.save(update_fields=["is_read", "is_resolved", "resolved_by", "resolved_at", "updated_at"])
        messages.success(request, f"Resolved AI alert: {alert.title}")

    elif action == "decide_staff_leave" and role == "1":
        leave = get_object_or_404(LeaveReportStaff, id=item_id)
        decision = request.POST.get("decision")
        leave.status = 1 if decision == "approve" else -1
        leave.save(update_fields=["status", "updated_at"])
        label = "Approved" if leave.status == 1 else "Rejected"
        messages.success(request, f"{label} leave request for {leave.staff.admin.get_full_name()}.")

    elif action == "decide_student_leave" and role in ("4", "2", "6"):
        leave = get_object_or_404(LeaveReportStudent, id=item_id)
        decision = request.POST.get("decision")
        allowed = role == "4"
        if role in ("2", "6"):
            staff = Staff.objects.filter(admin=request.user).first()
            allowed = bool(staff and staff.class_teacher and leave.student.course_id == staff.course_id)
        if not allowed:
            messages.error(request, "You are not authorized to respond to this leave request.")
        elif decision == "forward" and role in ("2", "6"):
            leave.status = 0
            leave.forwarded_to_admin = True
            leave.save(update_fields=["status", "forwarded_to_admin", "updated_at"])
            messages.success(request, f"Forwarded {leave.student.admin.get_full_name()}'s leave request to Director of Studies (DOS).")
        else:
            leave.status = 1 if decision == "approve" else -1
            leave.forwarded_to_admin = False
            leave.save(update_fields=["status", "forwarded_to_admin", "updated_at"])
            label = "Approved" if leave.status == 1 else "Rejected"
            messages.success(request, f"{label} leave request for {leave.student.admin.get_full_name()}.")

    elif action == "reply_staff_feedback" and role == "1":
        fb = get_object_or_404(FeedbackStaff, id=item_id)
        reply_text = request.POST.get("reply", "").strip()
        if not reply_text:
            messages.error(request, "Please enter a reply message.")
        else:
            fb.reply = reply_text
            fb.save(update_fields=["reply", "updated_at"])
            messages.success(request, f"Reply sent to {fb.staff.admin.get_full_name()}.")

    elif action == "reply_student_feedback" and role in ("4", "2", "6"):
        fb = get_object_or_404(FeedbackStudent, id=item_id)
        allowed = role == "4"
        if role in ("2", "6"):
            staff = Staff.objects.filter(admin=request.user).first()
            taught_course_ids = set(
                Subject.objects.filter(staff=staff).values_list("course_id", flat=True)
            ) if staff else set()
            if staff and staff.course_id:
                taught_course_ids.add(staff.course_id)
            allowed = fb.student.course_id in taught_course_ids
        if not allowed:
            messages.error(request, "You are not authorized to reply to this student feedback.")
        else:
            reply_text = request.POST.get("reply", "").strip()
            if not reply_text:
                messages.error(request, "Please enter a reply message.")
            else:
                fb.reply = reply_text
                fb.save(update_fields=["reply", "updated_at"])
                messages.success(request, f"Reply sent to {fb.student.admin.get_full_name()}.")

    elif action == "reply_message":
        original = get_object_or_404(StudentMessage, id=item_id, receiver=request.user)
        reply_text = request.POST.get("reply", "").strip()
        if not reply_text:
            messages.error(request, "Please type a reply before sending.")
        else:
            original.is_read = True
            original.save(update_fields=["is_read"])
            StudentMessage.objects.create(
                sender=request.user,
                receiver=original.sender,
                subject=original.subject or "Reply",
                message=reply_text,
                parent_message=original,
            )
            messages.success(request, f"Reply sent to {original.sender.get_full_name() or original.sender.email}!")

    elif action == "update_welfare" and role in ("2", "6"):
        staff = Staff.objects.filter(admin=request.user, class_teacher=True).first()
        if staff:
            record = get_object_or_404(StudentWelfareRecord, id=item_id, student__course=staff.course)
            new_status = request.POST.get("status", "").upper()
            if new_status in {c[0] for c in StudentWelfareRecord.STATUS_CHOICES}:
                record.status = new_status
                note = request.POST.get("action_taken", "").strip()
                if note:
                    record.action_taken = note
                record.save()
                messages.success(request, f"Updated welfare case for {record.student.admin.get_full_name()}.")

    elif action == "update_exam_status" and role == "4":
        exam = get_object_or_404(Examination, id=item_id)
        new_status = request.POST.get("status", "").upper()
        if new_status in {c[0] for c in Examination.STATUS_CHOICES}:
            exam.status = new_status
            exam.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Updated '{exam.name}' to {exam.get_status_display()}.")

    elif action == "read_staff_announcement" and role in ("2", "6"):
        staff = Staff.objects.filter(admin=request.user).first()
        if staff:
            notif = get_object_or_404(NotificationStaff, id=item_id, staff=staff)
            notif.is_read = True
            notif.save(update_fields=["is_read", "updated_at"])
            messages.success(request, "Announcement marked as read.")

    elif action == "read_student_announcement" and role == "3":
        student = Student.objects.filter(admin=request.user).first()
        if student:
            notif = get_object_or_404(NotificationStudent, id=item_id, student=student)
            notif.is_read = True
            notif.save(update_fields=["is_read", "updated_at"])
            messages.success(request, "Announcement marked as read.")

    elif action == "respond_teacher_performance" and role in ("2", "6"):
        staff = Staff.objects.filter(admin=request.user).first()
        if staff:
            perf = get_object_or_404(TeacherPerformanceFeedback, id=item_id, staff=staff)
            perf.teacher_response = request.POST.get("teacher_response", "").strip()
            perf.acknowledged_by_teacher = True
            perf.acknowledged_at = timezone.now()
            perf.save(update_fields=["teacher_response", "acknowledged_by_teacher", "acknowledged_at", "updated_at"])
            messages.success(request, "Performance feedback acknowledged and response saved.")

    elif action == "reply_assignment_comment":
        original = get_object_or_404(
            AssignmentComment.objects.select_related(
                "assignment", "assignment__staff__admin", "submission", "submission__student__admin"
            ),
            id=item_id,
            submission__isnull=False,
        )
        is_teacher = original.assignment.staff.admin_id == request.user.id
        is_student = original.submission.student.admin_id == request.user.id
        if not (is_teacher or is_student):
            messages.error(request, "Unauthorized to reply to this private message.")
        else:
            reply_text = request.POST.get("reply", "").strip()
            if not reply_text:
                messages.error(request, "Please type a reply before sending.")
            else:
                AssignmentComment.objects.filter(
                    submission=original.submission, is_read_by_recipient=False
                ).exclude(author=request.user).update(is_read_by_recipient=True)
                AssignmentComment.objects.create(
                    assignment=original.assignment,
                    submission=original.submission,
                    author=request.user,
                    body=reply_text,
                    is_read_by_recipient=False,
                )
                messages.success(
                    request,
                    f"Reply sent on '{original.assignment.title}'!",
                )

    else:
        messages.error(request, "Unsupported or unauthorized notification action.")

    return redirect(next_url)


@login_required
def assignment_submission_document(request, submission_id):
    """Printable JASS official document sheet for a student's submitted assignment."""
    submission = get_object_or_404(
        AssignmentSubmission.objects.select_related(
            "assignment", "assignment__subject", "assignment__subject__course",
            "assignment__staff__admin", "student__admin", "graded_by"
        ),
        id=submission_id,
    )
    role = str(getattr(request.user, "user_type", ""))
    allowed = (
        role in ("1", "4")
        or submission.student.admin_id == request.user.id
        or submission.assignment.staff.admin_id == request.user.id
    )
    if not allowed:
        return HttpResponse("Forbidden", status=403)

    context = {
        "page_title": submission.document_title or submission.assignment.title,
        "submission": submission,
        "assignment": submission.assignment,
    }
    return render(request, "main_app/assignment_submission_document.html", context)
