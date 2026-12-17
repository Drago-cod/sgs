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
    Session,
    Staff,
    Student,
    StudentMessage,
    StudentWelfareRecord,
    Subject,
    TeacherPerformanceFeedback,
)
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
    if request.user != None:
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
    except Exception as e:
        return None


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
