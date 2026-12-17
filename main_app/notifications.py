"""
Unified Role-Aware Actionable Notifications Builder.

Collects notifications across all 6 roles (Principal/Admin, DOS, Class Teacher,
Subject Teacher, Bursar/Accountant, Student) with metadata for inline quick
responses (reply, approve, reject, forward, resolve, mark read).
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone

from .models import (
    AIAttendanceNotification,
    Assignment,
    AssignmentComment,
    AssignmentSubmission,
    Course,
    Examination,
    FeePayment,
    FeeStructure,
    FeedbackStaff,
    FeedbackStudent,
    LeaveReportStaff,
    LeaveReportStudent,
    LessonAttendanceSession,
    NotificationStaff,
    NotificationStudent,
    ReceptionAttendanceLog,
    Staff,
    Student,
    StudentMessage,
    StudentWelfareRecord,
    Subject,
    TeacherPerformanceFeedback,
    TimetableEntry,
    VirtualClassroom,
    OnlineAssessment,
)


def _ts(dt):
    if dt is None:
        return timezone.now()
    if hasattr(dt, "hour"):
        return dt
    return timezone.make_aware(
        timezone.datetime.combine(dt, timezone.datetime.min.time())
    )


def get_user_notifications(user, limit=30):
    """Return a list of actionable notification dicts for the given user."""
    if not user or not user.is_authenticated:
        return []

    role = str(getattr(user, "user_type", ""))
    items = []
    now = timezone.now()
    today = timezone.localdate()

    # 1. Principal / Administrator — STAFF AFFAIRS ONLY
    if role == "1":
        for alert in AIAttendanceNotification.objects.filter(
            is_resolved=False, target_type="TEACHER"
        ).order_by("-created_at")[:10]:
            items.append({
                "id": alert.id,
                "kind": "ai_alert",
                "category": "Staff AI Attendance",
                "severity": alert.severity,
                "icon": "fa-robot",
                "title": alert.title,
                "message": alert.message,
                "recommendation": alert.recommendation,
                "created_at": alert.created_at,
                "is_unread": not alert.is_read,
                "needs_action": True,
                "link": reverse("admin_ai_attendance_dashboard"),
            })

        for leave in LeaveReportStaff.objects.filter(status=0).select_related(
            "staff__admin"
        ).order_by("-created_at")[:8]:
            items.append({
                "id": leave.id,
                "kind": "staff_leave",
                "category": "Staff Leave Request",
                "severity": "HIGH",
                "icon": "fa-calendar-minus",
                "title": f"{leave.staff.admin.get_full_name()} requested {leave.get_leave_category_display()}",
                "message": f"Dates: {leave.date} — {leave.message}",
                "created_at": leave.created_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("view_staff_leave"),
            })

        for fb in FeedbackStaff.objects.filter(reply__in=["", None]).select_related(
            "staff__admin"
        ).order_by("-created_at")[:8]:
            items.append({
                "id": fb.id,
                "kind": "staff_feedback",
                "category": "Staff Feedback",
                "severity": "MEDIUM",
                "icon": "fa-comment-dots",
                "title": f"Feedback from {fb.staff.admin.get_full_name()}",
                "message": fb.feedback,
                "created_at": fb.created_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("staff_feedback_message"),
            })

        for lr in LessonAttendanceSession.objects.filter(
            report_status="FORWARDED_TO_ADMIN", admin_acknowledged=False
        ).select_related("teacher__admin", "subject", "course", "forwarded_by_dos").order_by(
            "-forwarded_to_admin_at"
        )[:8]:
            items.append({
                "id": lr.id,
                "kind": "info_link",
                "category": "Teacher Lesson Report (DOS)",
                "severity": "HIGH" if lr.missed_count > 0 else "MEDIUM",
                "icon": "fa-chalkboard-teacher",
                "title": f"{lr.teacher.admin.get_full_name()} — {lr.subject.name} ({lr.course.name})",
                "message": (
                    f"Lesson taught: {lr.lesson_topic} · Attended: {lr.attended_count} · "
                    f"Missed: {lr.missed_count} (of {lr.total_students})."
                    + (f" DOS Remarks: {lr.dos_remarks}" if lr.dos_remarks else "")
                ),
                "created_at": lr.forwarded_to_admin_at or lr.updated_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("admin_teacher_lesson_reports"),
            })

        # Reception Check-In / Check-Out logs for Staff, DOS, and Bursar -> Admin
        for rec in ReceptionAttendanceLog.objects.filter(
            date=timezone.localdate(), sent_to_admin=True
        ).select_related("user").order_by("-updated_at")[:8]:
            in_str = rec.check_in_time.strftime("%H:%M") if rec.check_in_time else "—"
            out_str = rec.check_out_time.strftime("%H:%M") if rec.check_out_time else "On Campus"
            items.append({
                "id": rec.id,
                "kind": "info_link",
                "category": f"Reception · {rec.get_role_snapshot_display()}",
                "severity": "HIGH" if rec.status == "LATE" else "LOW",
                "icon": "fa-door-open",
                "title": f"{rec.user.get_full_name()} ({rec.get_status_display()})",
                "message": f"Check-In: {in_str} · Check-Out: {out_str}" + (f" · {rec.notes}" if rec.notes else ""),
                "created_at": rec.updated_at,
                "is_unread": rec.status == "LATE",
                "needs_action": False,
                "link": reverse("admin_reception_attendance"),
            })

    # 2. Director of Studies (DOS) — STUDENT AFFAIRS & ACADEMICS
    elif role == "4":
        for alert in AIAttendanceNotification.objects.filter(
            is_resolved=False, target_type="STUDENT"
        ).order_by("-created_at")[:8]:
            items.append({
                "id": alert.id,
                "kind": "ai_alert",
                "category": "Student AI Attendance",
                "severity": alert.severity,
                "icon": "fa-robot",
                "title": alert.title,
                "message": alert.message,
                "recommendation": alert.recommendation,
                "created_at": alert.created_at,
                "is_unread": not alert.is_read,
                "needs_action": True,
                "link": reverse("admin_ai_attendance_dashboard"),
            })

        for leave in LeaveReportStudent.objects.filter(
            status=0
        ).select_related("student__admin", "student__course").order_by(
            "-forwarded_to_admin", "-created_at"
        )[:8]:
            cat_label = "Forwarded Student Leave" if leave.forwarded_to_admin else "Student Leave Request"
            items.append({
                "id": leave.id,
                "kind": "student_leave_admin",
                "category": cat_label,
                "severity": "HIGH",
                "icon": "fa-calendar-check",
                "title": f"{leave.student.admin.get_full_name()} ({leave.student.course.name if leave.student.course else 'Student'})",
                "message": f"{leave.get_leave_category_display()} ({leave.date}): {leave.message}",
                "created_at": leave.created_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("view_student_leave"),
            })

        for fb in FeedbackStudent.objects.filter(reply__in=["", None]).select_related(
            "student__admin"
        ).order_by("-created_at")[:8]:
            items.append({
                "id": fb.id,
                "kind": "student_feedback",
                "category": "Student Feedback",
                "severity": "MEDIUM",
                "icon": "fa-comments",
                "title": f"Feedback from {fb.student.admin.get_full_name()}",
                "message": fb.feedback,
                "created_at": fb.created_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("student_feedback_message"),
            })

        for lr in LessonAttendanceSession.objects.filter(
            report_status="SUBMITTED_TO_DOS"
        ).select_related("teacher__admin", "subject", "course").order_by("-sent_to_dos_at")[:8]:
            items.append({
                "id": lr.id,
                "kind": "info_link",
                "category": "Lesson Attendance Report",
                "severity": "HIGH",
                "icon": "fa-qrcode",
                "title": f"{lr.teacher.admin.get_full_name()} — {lr.subject.name} ({lr.course.name})",
                "message": (
                    f"Lesson taught: {lr.lesson_topic} · Attended: {lr.attended_count} · "
                    f"Missed: {lr.missed_count} — Ready to forward to Admin."
                ),
                "created_at": lr.sent_to_dos_at or lr.updated_at,
                "is_unread": True,
                "needs_action": True,
                "link": reverse("dos_lesson_attendance_reports"),
            })

        # Reception Check-In / Check-Out logs for Teaching Staff ONLY -> DOS (DOS & Bursar excluded!)
        for rec in ReceptionAttendanceLog.objects.filter(
            date=timezone.localdate(), sent_to_dos=True, role_snapshot__in=("2", "6")
        ).select_related("user").order_by("-updated_at")[:8]:
            in_str = rec.check_in_time.strftime("%H:%M") if rec.check_in_time else "—"
            out_str = rec.check_out_time.strftime("%H:%M") if rec.check_out_time else "On Campus"
            items.append({
                "id": rec.id,
                "kind": "info_link",
                "category": "Staff Reception Check-In",
                "severity": "HIGH" if rec.status == "LATE" else "LOW",
                "icon": "fa-door-open",
                "title": f"{rec.user.get_full_name()} ({rec.get_status_display()})",
                "message": f"Check-In: {in_str} · Check-Out: {out_str}",
                "created_at": rec.updated_at,
                "is_unread": rec.status == "LATE",
                "needs_action": False,
                "link": reverse("dos_reception_attendance"),
            })

        for exam in Examination.objects.filter(
            status__in=["UPCOMING", "ONGOING", "COMPLETED"]
        ).select_related("course", "session").order_by("start_date")[:8]:
            items.append({
                "id": exam.id,
                "kind": "dos_exam",
                "category": "Examination Schedule",
                "severity": "HIGH" if exam.status == "ONGOING" else "MEDIUM",
                "icon": "fa-file-signature",
                "title": f"{exam.name} ({exam.course.name if exam.course else 'All Classes'})",
                "message": f"Status: {exam.get_status_display()} · {exam.start_date} to {exam.end_date}",
                "current_status": exam.status,
                "created_at": exam.updated_at or exam.created_at,
                "is_unread": exam.status in ("UPCOMING", "ONGOING"),
                "needs_action": True,
                "link": reverse("dos_manage_exams"),
            })

        scheduled_subject_ids = set(
            TimetableEntry.objects.values_list("subject_id", flat=True)
        )
        for subject in Subject.objects.exclude(id__in=scheduled_subject_ids).select_related(
            "course", "staff__admin"
        )[:6]:
            items.append({
                "id": subject.id,
                "kind": "info_link",
                "category": "Timetable Setup",
                "severity": "MEDIUM",
                "icon": "fa-calendar-week",
                "title": f"Unscheduled Subject: {subject.name}",
                "message": f"{subject.course.name} ({subject.staff.admin.get_full_name()}) has no timetable slot yet.",
                "created_at": subject.created_at,
                "is_unread": True,
                "needs_action": True,
                "action_label": "Add to Timetable",
                "link": f"{reverse('dos_manage_timetable')}?course={subject.course_id}",
            })

    # 3 & 4. Class Teacher ('6') and Subject Teacher ('2')
    elif role in ("2", "6"):
        staff = Staff.objects.filter(admin=user).first()
        if staff:
            # Direct student messages (for Class Teachers)
            for msg in StudentMessage.objects.filter(
                receiver=user, is_read=False
            ).select_related("sender").order_by("-created_at")[:8]:
                items.append({
                    "id": msg.id,
                    "sender_id": msg.sender_id,
                    "kind": "direct_message",
                    "category": "Student Message",
                    "severity": "HIGH",
                    "icon": "fa-envelope",
                    "title": f"Message from {msg.sender.get_full_name() or msg.sender.email}",
                    "message": f"{msg.subject}: {msg.message}" if msg.subject != "No Subject" else msg.message,
                    "created_at": msg.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "link": f"{reverse('class_teacher_messages')}?student_id={msg.sender_id}",
                })

            if staff.class_teacher and staff.course_id:
                for leave in LeaveReportStudent.objects.filter(
                    student__course=staff.course, status=0
                ).select_related("student__admin").order_by("-created_at")[:8]:
                    items.append({
                        "id": leave.id,
                        "kind": "student_leave_teacher",
                        "category": "Student Leave Request",
                        "severity": "HIGH",
                        "icon": "fa-calendar-check",
                        "title": f"{leave.student.admin.get_full_name()} requested {leave.get_leave_category_display()}",
                        "message": f"Dates: {leave.date} — {leave.message}",
                        "created_at": leave.created_at,
                        "is_unread": True,
                        "needs_action": True,
                        "link": reverse("view_student_leave"),
                    })

                for welfare in StudentWelfareRecord.objects.filter(
                    student__course=staff.course, status__in=["OPEN", "IN_PROGRESS"]
                ).select_related("student__admin").order_by("-created_at")[:6]:
                    items.append({
                        "id": welfare.id,
                        "kind": "welfare_case",
                        "category": "Student Welfare",
                        "severity": "MEDIUM",
                        "icon": "fa-hands-helping",
                        "title": f"{welfare.student.admin.get_full_name()} · {welfare.get_category_display()}",
                        "message": welfare.summary,
                        "current_status": welfare.status,
                        "created_at": welfare.created_at,
                        "is_unread": welfare.status == "OPEN",
                        "needs_action": True,
                        "link": reverse("class_teacher_welfare"),
                    })

                for fb in FeedbackStudent.objects.filter(
                    student__course=staff.course, reply__in=["", None]
                ).select_related("student__admin").order_by("-created_at")[:6]:
                    items.append({
                        "id": fb.id,
                        "kind": "student_feedback",
                        "category": "Student Feedback",
                        "severity": "MEDIUM",
                        "icon": "fa-comments",
                        "title": f"Feedback from {fb.student.admin.get_full_name()}",
                        "message": fb.feedback,
                        "created_at": fb.created_at,
                        "is_unread": True,
                        "needs_action": True,
                        "link": reverse("student_feedback_message"),
                    })

            # Unread student private comments / replies on this teacher's assignments
            for pc in AssignmentComment.objects.filter(
                assignment__staff=staff,
                submission__isnull=False,
                is_read_by_recipient=False,
            ).exclude(author=user).select_related(
                "author", "assignment", "assignment__subject", "submission"
            ).order_by("-created_at")[:10]:
                items.append({
                    "id": pc.id,
                    "kind": "assignment_private_comment",
                    "category": f"Private Message · {pc.assignment.subject.name}",
                    "severity": "HIGH",
                    "icon": "fa-comment-dots",
                    "title": f"{pc.author.get_full_name() or pc.author.email} replied on '{pc.assignment.title}'",
                    "message": pc.body,
                    "created_at": pc.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "link": reverse("staff_assignment_submissions", args=[pc.assignment_id]),
                })

            # Student assignment submissions awaiting teacher grading
            for sub in AssignmentSubmission.objects.filter(
                assignment__staff=staff, status__in=["TURNED_IN", "LATE"]
            ).select_related("student__admin", "assignment", "assignment__subject").order_by("-turned_in_at")[:6]:
                items.append({
                    "id": sub.id,
                    "kind": "info_link",
                    "category": "Assignment Turned In",
                    "severity": "HIGH" if sub.status == "LATE" else "MEDIUM",
                    "icon": "fa-file-alt",
                    "title": f"{sub.student.admin.get_full_name()} submitted '{sub.assignment.title}'",
                    "message": f"{sub.assignment.subject.name} · {sub.get_status_display()}",
                    "created_at": sub.turned_in_at or sub.updated_at,
                    "is_unread": True,
                    "needs_action": True,
                    "action_label": "Review & Grade",
                    "link": reverse("staff_assignment_submissions", args=[sub.assignment_id]),
                })

            # Admin / DOS teacher performance feedback awaiting acknowledgement
            for perf in TeacherPerformanceFeedback.objects.filter(
                staff=staff, acknowledged_by_teacher=False
            ).select_related("reviewer").order_by("-created_at")[:6]:
                reviewer_name = (
                    perf.reviewer.get_full_name()
                    if perf.reviewer else "School Leadership"
                )
                items.append({
                    "id": perf.id,
                    "kind": "teacher_performance",
                    "category": f"Performance Feedback ({perf.rating}/5)",
                    "severity": "HIGH" if perf.rating <= 2 else "MEDIUM",
                    "icon": "fa-star",
                    "title": f"{perf.get_category_display()} Review by {reviewer_name}",
                    "message": perf.strengths + (
                        f" | Improvement: {perf.areas_for_improvement}"
                        if perf.areas_for_improvement else ""
                    ),
                    "recommendation": perf.recommendations,
                    "created_at": perf.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "link": reverse("staff_performance_feedback"),
                })

            # Live Staff Virtual Meetings hosted by Principal / DOS
            for sm in VirtualClassroom.objects.filter(
                audience="STAFF", status="LIVE"
            ).order_by("-started_at")[:4]:
                if not sm.invited_staff.exists() or sm.invited_staff.filter(id=staff.id).exists():
                    items.append({
                        "id": sm.id,
                        "kind": "info_link",
                        "category": "Live Staff Meeting",
                        "severity": "CRITICAL",
                        "icon": "fa-video",
                        "title": f"LIVE STAFF MEETING: {sm.title}",
                        "message": f"Hosted by {sm.host_display_name}. Click to join the live staff virtual meeting.",
                        "created_at": sm.started_at or sm.scheduled_start,
                        "is_unread": True,
                        "needs_action": True,
                        "action_label": "Join Staff Meeting",
                        "link": reverse("elearning_classroom_room", args=[sm.id]),
                    })

            # Admin announcements sent to this staff member
            for notif in NotificationStaff.objects.filter(staff=staff).order_by("-created_at")[:8]:
                items.append({
                    "id": notif.id,
                    "kind": "staff_announcement",
                    "category": "Admin Announcement",
                    "severity": "MEDIUM" if not notif.is_read else "LOW",
                    "icon": "fa-bullhorn",
                    "title": "Announcement from Administration",
                    "message": notif.message,
                    "created_at": notif.created_at,
                    "is_unread": not notif.is_read,
                    "needs_action": not notif.is_read,
                    "link": reverse("staff_view_notification"),
                })

            # Recent replies on staff feedback
            for fb in FeedbackStaff.objects.filter(staff=staff).exclude(
                reply__in=["", None]
            ).order_by("-updated_at")[:4]:
                items.append({
                    "id": fb.id,
                    "kind": "info_link",
                    "category": "Feedback Reply",
                    "severity": "LOW",
                    "icon": "fa-reply",
                    "title": "Admin replied to your feedback",
                    "message": fb.reply,
                    "created_at": fb.updated_at,
                    "is_unread": False,
                    "needs_action": False,
                    "action_label": "View Feedback",
                    "link": reverse("staff_feedback"),
                })

    # 5. Bursar / Accountant
    elif role == "5":
        structures_by_course = {}
        for fs in FeeStructure.objects.all():
            structures_by_course[fs.course_id] = (
                structures_by_course.get(fs.course_id, Decimal("0.00")) + fs.amount
            )

        for course in Course.objects.all():
            if course.id not in structures_by_course:
                items.append({
                    "id": course.id,
                    "kind": "info_link",
                    "category": "Fee Configuration",
                    "severity": "MEDIUM",
                    "icon": "fa-file-invoice-dollar",
                    "title": f"No Fee Structure for {course.name}",
                    "message": f"Configure school fees for {course.name} to enable balance tracking.",
                    "created_at": course.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "action_label": "Set Fees",
                    "link": reverse("bursar_fee_structures"),
                })

        payments_by_student = {
            row["student_id"]: row["total"] or Decimal("0.00")
            for row in FeePayment.objects.values("student_id").annotate(total=Sum("amount_paid"))
        }
        for student in Student.objects.select_related("admin", "course").all():
            expected = structures_by_course.get(student.course_id, Decimal("0.00"))
            paid = payments_by_student.get(student.id, Decimal("0.00"))
            balance = expected - paid
            if expected > 0 and balance > 0:
                items.append({
                    "id": student.id,
                    "kind": "info_link",
                    "category": "Outstanding Fee Balance",
                    "severity": "HIGH" if paid == 0 else "MEDIUM",
                    "icon": "fa-coins",
                    "title": f"{student.admin.get_full_name()} owes {balance:.2f}",
                    "message": f"Class: {student.course.name if student.course else '—'} · Paid {paid:.2f} of {expected:.2f}",
                    "created_at": now,
                    "is_unread": True,
                    "needs_action": True,
                    "action_label": "Record Payment",
                    "link": reverse("bursar_payments"),
                })

    # 6. Student
    elif role == "3":
        student = Student.objects.filter(admin=user).first()
        if student:
            for msg in StudentMessage.objects.filter(
                receiver=user, is_read=False
            ).select_related("sender").order_by("-created_at")[:8]:
                items.append({
                    "id": msg.id,
                    "sender_id": msg.sender_id,
                    "kind": "direct_message",
                    "category": "Class Teacher Message",
                    "severity": "HIGH",
                    "icon": "fa-envelope",
                    "title": f"Message from {msg.sender.get_full_name() or msg.sender.email}",
                    "message": msg.message,
                    "created_at": msg.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "link": reverse("student_messages"),
                })

            for notif in NotificationStudent.objects.filter(student=student).order_by("-created_at")[:8]:
                items.append({
                    "id": notif.id,
                    "kind": "student_announcement",
                    "category": "School Announcement",
                    "severity": "MEDIUM" if not notif.is_read else "LOW",
                    "icon": "fa-bullhorn",
                    "title": "Announcement from Administration",
                    "message": notif.message,
                    "created_at": notif.created_at,
                    "is_unread": not notif.is_read,
                    "needs_action": not notif.is_read,
                    "link": reverse("student_view_notification"),
                })

            # Unread teacher private comments on this student's assignment submissions
            for pc in AssignmentComment.objects.filter(
                submission__student=student,
                is_read_by_recipient=False,
            ).exclude(author=user).select_related(
                "author", "assignment", "assignment__subject", "submission"
            ).order_by("-created_at")[:10]:
                items.append({
                    "id": pc.id,
                    "kind": "assignment_private_comment",
                    "category": f"Teacher Private Message · {pc.assignment.subject.name}",
                    "severity": "HIGH",
                    "icon": "fa-comment-dots",
                    "title": f"{pc.author.get_full_name() or pc.author.email} messaged you on '{pc.assignment.title}'",
                    "message": pc.body,
                    "created_at": pc.created_at,
                    "is_unread": True,
                    "needs_action": True,
                    "link": reverse("student_assignment_workspace", args=[pc.assignment_id]),
                })

            # Graded or returned-for-revision assignments for this student
            for sub in AssignmentSubmission.objects.filter(
                student=student, status__in=["GRADED", "RETURNED"]
            ).select_related("assignment", "assignment__subject").order_by("-graded_at")[:5]:
                is_rev = sub.status == "RETURNED"
                items.append({
                    "id": sub.id,
                    "kind": "info_link",
                    "category": "Revision Requested" if is_rev else "Assignment Graded",
                    "severity": "HIGH" if is_rev else "LOW",
                    "icon": "fa-clipboard-check",
                    "title": f"{sub.assignment.title} ({sub.assignment.subject.name})",
                    "message": (
                        f"Returned for revision: {sub.teacher_feedback or 'Please review comments and resubmit.'}"
                        if is_rev else
                        f"Score: {sub.score:.1f}/{sub.assignment.max_score:.0f} — {sub.teacher_feedback or 'Graded by teacher.'}"
                    ),
                    "created_at": sub.graded_at or sub.updated_at,
                    "is_unread": is_rev,
                    "needs_action": is_rev,
                    "action_label": "Open Workspace",
                    "link": reverse("student_assignment_workspace", args=[sub.assignment_id]),
                })

            if student.course_id:
                for vc in VirtualClassroom.objects.filter(
                    course=student.course, status="LIVE"
                ).select_related("subject")[:4]:
                    items.append({
                        "id": vc.id,
                        "kind": "info_link",
                        "category": "Live Virtual Class",
                        "severity": "CRITICAL",
                        "icon": "fa-video",
                        "title": f"LIVE NOW: {vc.title} ({vc.subject.name})",
                        "message": "Your teacher has started a live online lesson. Join now to record attendance.",
                        "created_at": vc.started_at or vc.scheduled_start,
                        "is_unread": True,
                        "needs_action": True,
                        "action_label": "Join Live Class",
                        "link": reverse("elearning_classroom_room", args=[vc.id]),
                    })

                soon = today + timedelta(days=7)
                for item in Assignment.objects.filter(
                    subject__course=student.course,
                    due_date__gte=today,
                    due_date__lte=soon,
                ).select_related("subject", "staff__admin").order_by("due_date")[:6]:
                    items.append({
                        "id": item.id,
                        "kind": "info_link",
                        "category": "Upcoming Assignment",
                        "severity": "MEDIUM",
                        "icon": "fa-tasks",
                        "title": f"{item.title} ({item.subject.name})",
                        "message": f"Due {item.due_date.strftime('%b %d, %Y')} · {item.description[:100]}",
                        "created_at": item.created_at,
                        "is_unread": True,
                        "needs_action": True,
                        "action_label": "Open Assignments",
                        "link": reverse("student_assignments"),
                    })

            for fb in FeedbackStudent.objects.filter(student=student).exclude(
                reply__in=["", None]
            ).order_by("-updated_at")[:4]:
                items.append({
                    "id": fb.id,
                    "kind": "info_link",
                    "category": "Feedback Reply",
                    "severity": "LOW",
                    "icon": "fa-reply",
                    "title": "Admin replied to your feedback",
                    "message": fb.reply,
                    "created_at": fb.updated_at,
                    "is_unread": False,
                    "needs_action": False,
                    "action_label": "View Feedback",
                    "link": reverse("student_feedback"),
                })

    items.sort(key=lambda x: (not x["is_unread"], -_ts(x["created_at"]).timestamp()))
    return items[:limit]
