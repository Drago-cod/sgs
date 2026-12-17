import json
import os
import logging

from django.contrib import messages
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import *
from .middleware import get_user_home_url
from .models import *
from .ai_attendance import (
    TEACHER_LATE_CUTOFF,
    analyze_student_attendance,
    analyze_teacher_attendance,
    auto_record_teacher_activity,
)
from django.db.models import Q
from django.utils import timezone

#My additional imports
#import vonage
from django.conf import settings
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from datetime import datetime, timedelta
from reportlab.platypus.flowables import Image
from twilio.rest import Client

logger = logging.getLogger(__name__)

def staff_home(request):
    role = str(getattr(request.user, 'user_type', ''))
    if role in ('2', '6'):
        staff, _ = Staff.objects.get_or_create(
            admin=request.user,
            defaults={'class_teacher': role == '6'},
        )
    else:
        messages.error(request, "Access denied. Please log in with a teacher/staff account.")
        return redirect(get_user_home_url(request.user))
    total_students = Student.objects.filter(course=staff.course).count()
    total_leave = LeaveReportStaff.objects.filter(staff=staff).count()
    subjects = Subject.objects.filter(staff=staff)
    total_subject = subjects.count()
    attendance_list = Attendance.objects.filter(subject__in=subjects)
    total_attendance = attendance_list.count()
    attendance_list = []
    subject_list = []
    for subject in subjects:
        attendance_count = Attendance.objects.filter(subject=subject).count()
        subject_list.append(subject.name)
        attendance_list.append(attendance_count)
    today_teacher_attendance = TeacherAttendance.objects.filter(
        staff=staff, date=timezone.localdate()
    ).first()
    context = {
        'page_title': f'Staff Panel - {staff.admin.get_full_name()} ({staff.course})',
        'total_students': total_students,
        'total_attendance': total_attendance,
        'total_leave': total_leave,
        'total_subject': total_subject,
        'subject_list': subject_list,
        'attendance_list': attendance_list,
        'today_teacher_attendance': today_teacher_attendance,
    }
    return render(request, 'staff_template/home_content.html', context)


def _finalize_expired_lesson_sessions(qs=None):
    """Auto-finalize expired code attendance sessions so reports reach DOS promptly."""
    now = timezone.now()
    base = qs if qs is not None else LessonAttendanceSession.objects.all()
    for lesson in base.filter(is_active=True, expires_at__lt=now):
        lesson.finalize_and_send_to_dos()


def staff_take_attendance(request):
    staff = get_object_or_404(Staff, admin=request.user)
    subjects = Subject.objects.filter(staff_id=staff).select_related('course')
    sessions = Session.objects.all()
    _finalize_expired_lesson_sessions(LessonAttendanceSession.objects.filter(teacher=staff))

    active_sessions = LessonAttendanceSession.objects.filter(
        teacher=staff, is_active=True
    ).select_related('subject', 'course', 'session').order_by('-created_at')
    for ls in active_sessions:
        ls.refresh_counts(save=True)

    recent_lesson_sessions = LessonAttendanceSession.objects.filter(
        teacher=staff
    ).select_related('subject', 'course', 'session', 'forwarded_by_dos')[:15]

    active_session = active_sessions.first()
    active_checkin_url = ""
    active_checked_in = []
    if active_session:
        active_checkin_url = (
            request.build_absolute_uri(reverse('public_attendance_checkin'))
            + f"?code={active_session.code}"
        )
        active_checked_in = list(
            AttendanceReport.objects.filter(
                attendance=active_session.attendance,
                attendance_status__in=('PRESENT', 'TARDY'),
            ).select_related('student__admin').order_by('-updated_at')
        )

    context = {
        'subjects': subjects,
        'sessions': sessions,
        'active_session': active_session,
        'active_checkin_url': active_checkin_url,
        'active_checked_in': active_checked_in,
        'recent_lesson_sessions': recent_lesson_sessions,
        'today_str': timezone.localdate().isoformat(),
        'page_title': 'Take Attendance (Class Code / QR)'
    }

    return render(request, 'staff_template/staff_take_attendance.html', context)


@require_POST
def staff_generate_attendance_code(request):
    """Teacher starts a class attendance session, generates a unique class code/QR, and notifies class students."""
    staff = get_object_or_404(Staff, admin=request.user)
    subject_id = request.POST.get('subject')
    session_id = request.POST.get('session')
    lesson_topic = (request.POST.get('lesson_topic') or '').strip()
    lesson_notes = (request.POST.get('lesson_notes') or '').strip()
    date_str = (request.POST.get('date') or '').strip()
    try:
        duration_minutes = int(request.POST.get('duration_minutes') or 30)
    except (TypeError, ValueError):
        duration_minutes = 30
    duration_minutes = max(5, min(180, duration_minutes))

    if not subject_id or not session_id or not lesson_topic:
        messages.error(request, "Please select Subject, Term, and enter the Lesson Taught (Topic).")
        return redirect('staff_take_attendance')

    subject = get_object_or_404(Subject, id=subject_id, staff=staff)
    term_session = get_object_or_404(Session, id=session_id)
    att_date = timezone.localdate()
    if date_str:
        try:
            att_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    attendance, _ = Attendance.objects.get_or_create(
        session=term_session,
        subject=subject,
        date=att_date,
    )

    # Generate unique class-prefixed code (e.g., F2-8K4M9P)
    prefix = "".join(ch for ch in subject.course.name.upper() if ch.isalnum())[:3] or "CLS"
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    import secrets as _secrets
    code = f"{prefix}-{''.join(_secrets.choice(alphabet) for _ in range(6))}"
    while LessonAttendanceSession.objects.filter(code=code).exists():
        code = f"{prefix}-{''.join(_secrets.choice(alphabet) for _ in range(6))}"

    expires_at = timezone.now() + timedelta(minutes=duration_minutes)
    lesson, created = LessonAttendanceSession.objects.update_or_create(
        attendance=attendance,
        defaults={
            'teacher': staff,
            'subject': subject,
            'course': subject.course,
            'session': term_session,
            'date': att_date,
            'lesson_topic': lesson_topic,
            'lesson_notes': lesson_notes,
            'code': code,
            'is_active': True,
            'expires_at': expires_at,
            'closed_at': None,
            'report_status': 'OPEN',
        },
    )
    lesson.refresh_counts(save=True)
    auto_record_teacher_activity(staff, att_date)

    # Notify enrolled students in this specific class with the attendance code
    enrolled_students = lesson.get_enrolled_students()
    NotificationStudent.objects.bulk_create([
        NotificationStudent(
            student=stu,
            message=(
                f"Attendance code for {subject.name} ({subject.course.name}) — "
                f"Lesson: {lesson_topic}. Code: {lesson.code} (valid {duration_minutes} min)."
            ),
        )
        for stu in enrolled_students
    ])

    messages.success(
        request,
        f"Attendance code {lesson.code} generated for {subject.course.name} — {subject.name} "
        f"(Lesson: {lesson_topic}). Share the code or QR with your students!",
    )
    return redirect('staff_take_attendance')


def staff_attendance_code_qr(request, lesson_id):
    """Serve a genuine ISO-standard SVG QR code encoding the student check-in URL + code."""
    staff = get_object_or_404(Staff, admin=request.user)
    lesson = get_object_or_404(LessonAttendanceSession, id=lesson_id, teacher=staff)
    checkin_url = (
        request.build_absolute_uri(reverse('public_attendance_checkin'))
        + f"?code={lesson.code}"
    )
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.graphics import renderSVG

    qr_widget = QrCodeWidget(checkin_url)
    bounds = qr_widget.getBounds()
    w = bounds[2] - bounds[0]
    h = bounds[3] - bounds[1]
    size = 220.0
    drawing = Drawing(size, size, transform=[size / w, 0, 0, size / h, 0, 0])
    drawing.add(qr_widget)
    svg_str = renderSVG.drawToString(drawing)
    return HttpResponse(svg_str, content_type='image/svg+xml')


def staff_attendance_code_status(request, lesson_id):
    """Live polling endpoint so the teacher sees students checking in in real time."""
    staff = get_object_or_404(Staff, admin=request.user)
    lesson = get_object_or_404(LessonAttendanceSession, id=lesson_id, teacher=staff)
    if lesson.is_active and timezone.now() > lesson.expires_at:
        lesson.finalize_and_send_to_dos()
    else:
        lesson.refresh_counts(save=True)
    checked_in = [
        {
            "name": r.student.admin.get_full_name(),
            "time": timezone.localtime(r.updated_at).strftime("%H:%M:%S"),
        }
        for r in AttendanceReport.objects.filter(
            attendance=lesson.attendance,
            attendance_status__in=('PRESENT', 'TARDY'),
        ).select_related('student__admin').order_by('-updated_at')
    ]
    return JsonResponse({
        "is_active": lesson.is_accepting_checkins,
        "report_status": lesson.report_status,
        "total_students": lesson.total_students,
        "attended_count": lesson.attended_count,
        "missed_count": lesson.missed_count,
        "attendance_rate": lesson.attendance_rate,
        "checked_in": checked_in,
    })


@require_POST
def staff_close_and_send_to_dos(request, lesson_id):
    """Close student check-ins, mark absent students, and send the lesson attendance report to DOS."""
    staff = get_object_or_404(Staff, admin=request.user)
    lesson = get_object_or_404(LessonAttendanceSession, id=lesson_id, teacher=staff)
    lesson.finalize_and_send_to_dos()
    auto_record_teacher_activity(staff, lesson.date)
    analyze_teacher_attendance(staff, reference_date=lesson.date, create_alerts=True)
    for stu in lesson.get_enrolled_students():
        analyze_student_attendance(stu, reference_date=lesson.date, create_alerts=True, actor=request.user)

    messages.success(
        request,
        f"Attendance closed & report sent to Director of Studies (DOS): "
        f"'{lesson.lesson_topic}' — {lesson.attended_count} attended, {lesson.missed_count} missed.",
    )
    return redirect('staff_take_attendance')


@csrf_exempt
def get_students(request):
    subject_id = request.POST.get('subject')
    session_id = request.POST.get('session')
    try:
        subject = get_object_or_404(Subject, id=subject_id)
        session = get_object_or_404(Session, id=session_id)
        students = Student.objects.filter(
            course_id=subject.course.id, session=session
        ).select_related('admin').order_by('admin__first_name', 'admin__last_name', 'admin__third_name')
        student_data = []
        for student in students:
            data = {
                    "id": student.id,
                    "name": student.admin.get_full_name()
                    }
            student_data.append(data)
        return JsonResponse(json.dumps(student_data), content_type='application/json', safe=False)
    except Exception:
        return JsonResponse(json.dumps([]), content_type='application/json', safe=False, status=400)



@csrf_exempt
def save_attendance(request):
    student_data = request.POST.get('student_ids')
    date = request.POST.get('date')
    subject_id = request.POST.get('subject')
    session_id = request.POST.get('session')
    try:
        students = json.loads(student_data)
    except (TypeError, json.JSONDecodeError):
        return HttpResponseBadRequest("Invalid attendance data")
    try:
        session = get_object_or_404(Session, id=session_id)
        subject = get_object_or_404(Subject, id=subject_id)

        # Check if an attendance object already exists for the given date and session
        attendance, created = Attendance.objects.get_or_create(session=session, subject=subject, date=date)

        for student_dict in students:
            student = get_object_or_404(Student, id=student_dict.get('id'))
            if student.course_id != subject.course_id or student.session_id != session.id:
                return HttpResponseBadRequest("Student is not enrolled in this class")

            # Check if an attendance report already exists for the student and the attendance object
            attendance_report, report_created = AttendanceReport.objects.get_or_create(student=student, attendance=attendance)

            # Update the status only if the attendance report was newly created
            if report_created:
                status = str(student_dict.get('status', '')).upper()
                if status in ('1', 'TRUE'):
                    status = 'PRESENT'
                elif status in ('0', 'FALSE'):
                    status = 'ABSENT'
                if status not in ('PRESENT', 'TARDY', 'ABSENT', 'EXCUSED', 'DISMISSED', 'PENDING'):
                    return HttpResponseBadRequest("Invalid attendance status")
                attendance_report.attendance_status = status
                attendance_report.status = status in ('PRESENT', 'TARDY')
                attendance_report.save()

        # Real-time AI attendance tracking for teacher & students
        auto_record_teacher_activity(subject.staff, attendance.date)
        analyze_teacher_attendance(subject.staff, reference_date=attendance.date, create_alerts=True)
        for student_dict in students:
            stu = Student.objects.filter(id=student_dict.get('id')).first()
            if stu:
                analyze_student_attendance(
                    stu, reference_date=attendance.date, create_alerts=True, actor=request.user
                )

    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid attendance request")

    return HttpResponse("OK")


def staff_update_attendance(request):
    staff = get_object_or_404(Staff, admin=request.user)
    subjects = Subject.objects.filter(staff_id=staff)
    sessions = Session.objects.all()
    context = {
        'subjects': subjects,
        'sessions': sessions,
        'page_title': 'Update Attendance'
    }

    return render(request, 'staff_template/staff_update_attendance.html', context)


@csrf_exempt
def get_student_attendance(request):
    attendance_date_id = request.POST.get('attendance_date_id')
    try:
        date = get_object_or_404(Attendance, id=attendance_date_id)
        attendance_data = AttendanceReport.objects.filter(attendance=date).select_related('student__admin').order_by(
            'student__admin__first_name', 'student__admin__last_name', 'student__admin__third_name'
        )
        student_data = []
        for attendance in attendance_data:
            data = {"id": attendance.student.admin.id,
                    "name": attendance.student.admin.get_full_name(),
                    "status": attendance.attendance_status}
            student_data.append(data)
        return JsonResponse(json.dumps(student_data), content_type='application/json', safe=False)
    except Exception:
        return JsonResponse(json.dumps([]), content_type='application/json', safe=False, status=400)


@csrf_exempt
def update_attendance(request):
    student_data = request.POST.get('student_ids')
    date = request.POST.get('date')
    try:
        students = json.loads(student_data)
    except (TypeError, json.JSONDecodeError):
        return HttpResponseBadRequest("Invalid attendance data")
    try:
        attendance = get_object_or_404(Attendance, id=date)

        for student_dict in students:
            student = get_object_or_404(
                Student, admin_id=student_dict.get('id'))
            attendance_report = get_object_or_404(AttendanceReport, student=student, attendance=attendance)
            status = str(student_dict.get('status', '')).upper()
            if status in ('1', 'TRUE'):
                status = 'PRESENT'
            elif status in ('0', 'FALSE'):
                status = 'ABSENT'
            if status not in ('PRESENT', 'TARDY', 'ABSENT', 'EXCUSED', 'DISMISSED', 'PENDING'):
                return HttpResponseBadRequest("Invalid attendance status")
            attendance_report.attendance_status = status
            attendance_report.status = status in ('PRESENT', 'TARDY')
            attendance_report.save()

        # Re-run AI attendance tracking after attendance update
        auto_record_teacher_activity(attendance.subject.staff, attendance.date)
        analyze_teacher_attendance(
            attendance.subject.staff, reference_date=attendance.date, create_alerts=True
        )
        for student_dict in students:
            stu = Student.objects.filter(admin_id=student_dict.get('id')).first()
            if stu:
                analyze_student_attendance(
                    stu, reference_date=attendance.date, create_alerts=True, actor=request.user
                )
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid attendance request")

    return HttpResponse("OK")


def staff_apply_leave(request):
    form = LeaveReportStaffForm(request.POST or None)
    staff = get_object_or_404(Staff, admin_id=request.user.id)
    context = {
        'form': form,
        'leave_history': LeaveReportStaff.objects.filter(staff=staff),
        'page_title': 'Apply for Leave'
    }
    if request.method == 'POST':
        if form.is_valid():
            try:
                start_date = form.cleaned_data['start_date']
                start_time = form.cleaned_data['start_time']
                end_date = form.cleaned_data['end_date']
                end_time = form.cleaned_data['end_time']
                category = form.cleaned_data['leave_category']
                reason = form.cleaned_data['message']

                obj = LeaveReportStaff(
                    staff=staff,
                    leave_category=category,
                    start_date=start_date,
                    start_time=start_time,
                    end_date=end_date,
                    end_time=end_time,
                    date=f"{start_date} {start_time} to {end_date} {end_time}",
                    message=f"[{category.title()}] {reason}",
                    status=0
                )
                obj.save()
                messages.success(
                    request, "Application for leave has been submitted for review")
                return redirect(reverse('staff_apply_leave'))
            except Exception:
                messages.error(request, "Could not apply!")
        else:
            messages.error(request, "Form has errors!")
    return render(request, "staff_template/staff_apply_leave.html", context)


def staff_feedback(request):
    form = FeedbackStaffForm(request.POST or None)
    staff = get_object_or_404(Staff, admin_id=request.user.id)
    context = {
        'form': form,
        'feedbacks': FeedbackStaff.objects.filter(staff=staff),
        'page_title': 'Add Feedback'
    }
    if request.method == 'POST':
        if form.is_valid():
            try:
                obj = form.save(commit=False)
                obj.staff = staff
                obj.save()
                messages.success(request, "Feedback submitted for review")
                return redirect(reverse('staff_feedback'))
            except Exception:
                messages.error(request, "Could not Submit!")
        else:
            messages.error(request, "Form has errors!")
    return render(request, "staff_template/staff_feedback.html", context)


def staff_view_profile(request):
    staff = get_object_or_404(Staff, admin=request.user)
    form = StaffEditForm(request.POST or None, request.FILES or None,instance=staff)
    context = {'form': form, 'page_title': 'View/Update Profile'}
    if request.method == 'POST':
        try:
            if form.is_valid():
                first_name = form.cleaned_data.get('first_name')
                last_name = form.cleaned_data.get('last_name')
                third_name = (form.cleaned_data.get('third_name') or '').strip()
                password = form.cleaned_data.get('password') or None
                address = form.cleaned_data.get('address')
                gender = form.cleaned_data.get('gender')
                passport = request.FILES.get('profile_pic') or None
                admin = staff.admin
                if password is not None:
                    admin.set_password(password)
                if passport is not None:
                    admin.profile_pic = passport
                admin.first_name = first_name
                admin.last_name = last_name
                admin.third_name = third_name
                admin.address = address
                admin.gender = gender
                admin.save()
                staff.save()
                messages.success(request, "Profile Updated!")
                return redirect(reverse('staff_view_profile'))
            else:
                messages.error(request, "Invalid Data Provided")
                return render(request, "staff_template/staff_view_profile.html", context)
        except Exception as e:
            messages.error(
                request, "Error Occured While Updating Profile " + str(e))
            return render(request, "staff_template/staff_view_profile.html", context)

    return render(request, "staff_template/staff_view_profile.html", context)


@csrf_exempt
def staff_fcmtoken(request):
    token = request.POST.get('token')
    try:
        staff_user = get_object_or_404(CustomUser, id=request.user.id)
        staff_user.fcm_token = token
        staff_user.save()
        return HttpResponse("True")
    except Exception as e:
        return HttpResponse("False")


def staff_view_notification(request):
    staff = get_object_or_404(Staff, admin=request.user)
    notifications = NotificationStaff.objects.filter(staff=staff)
    context = {
        'notifications': notifications,
        'page_title': "View Notifications"
    }
    return render(request, "staff_template/staff_view_notification.html", context)


def staff_add_result(request):
    staff = get_object_or_404(Staff, admin=request.user)
    subjects = Subject.objects.filter(staff=staff)
    sessions = Session.objects.all()
    context = {
        'page_title': 'Result Upload',
        'subjects': subjects,
        'sessions': sessions
    }
    if request.method == 'POST':
        try:
            student_id = request.POST.get('student_list')
            subject_id = request.POST.get('subject')
            test = request.POST.get('test')
            exam = request.POST.get('exam')
            student = get_object_or_404(Student, id=student_id)
            subject = get_object_or_404(Subject, id=subject_id)
            try:
                data = StudentResult.objects.get(
                    student=student, subject=subject)
                data.exam = exam
                data.test = test
                data.save()
                messages.success(request, "Scores Updated")
            except StudentResult.DoesNotExist:
                result = StudentResult(student=student, subject=subject, test=test, exam=exam)
                result.save()
                messages.success(request, "Scores Saved")
        except Exception as e:
            messages.warning(request, "Error Occured While Processing Form")
    return render(request, "staff_template/staff_add_result.html", context)


def calculate_grade(total_score):
    """Calculate grade based on total score"""
    if total_score >= 80:
        return 'A'
    elif total_score >= 70:
        return 'B'
    elif total_score >= 60:
        return 'C'
    elif total_score >= 50:
        return 'D'
    else:
        return 'F'

# Additional
@csrf_exempt
def send_student_result(request):
    if request.method != 'POST':
        return JsonResponse({
            'status': False,
            'message': 'Method not allowed'
        })
    
    student_id = request.POST.get('student_id')
    if not student_id:
        return JsonResponse({
            'status': False,
            'message': 'Student ID is required'
        })

    try:
        # Get student and their latest result
        student = Student.objects.get(id=student_id)
        result = StudentResult.objects.filter(student=student).latest('created_at')
        
        # Calculate total and grade
        total_score = float(result.test) + float(result.exam)
        grade = calculate_grade(total_score)
        
        # Send SMS
        success = send_result_sms(
            student=student,
            subject=result.subject,
            test_score=result.test,
            exam_score=result.exam,
            total_score=total_score,
            grade=grade
        )
        
        if success:
            return JsonResponse({
                'status': True,
                'message': 'Result sent successfully'
            })
        else:
            return JsonResponse({
                'status': False,
                'message': 'Failed to send SMS'
            })

    except Student.DoesNotExist:
        return JsonResponse({
            'status': False,
            'message': 'Student not found'
        })
    except StudentResult.DoesNotExist:
        return JsonResponse({
            'status': False,
            'message': 'No results found for this student'
        })
    except Exception as e:
        return JsonResponse({
            'status': False,
            'message': str(e)
        })

@csrf_exempt
def fetch_student_result(request):
    try:
        subject_id = request.POST.get('subject')
        student_id = request.POST.get('student')
        student = get_object_or_404(Student, id=student_id)
        subject = get_object_or_404(Subject, id=subject_id)
        result = StudentResult.objects.get(student=student, subject=subject)
        result_data = {
            'exam': result.exam,
            'test': result.test
        }
        return HttpResponse(json.dumps(result_data))
    except Exception as e:
        return HttpResponse('False')

@csrf_exempt
def send_result_sms(request, student_id):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        return JsonResponse({'status': False, 'message': 'Unauthorized'})

    student = get_object_or_404(Student, id=student_id)
    results = StudentResult.objects.filter(student=student)

    # Accept both JSON and form POST
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode())
        except Exception:
            data = {}
    else:
        data = request.POST

    phone_number = data.get('phone_number', '').strip()
    # If no phone provided, use student's phone
    if not phone_number:
        phone_number = (student.phone_number or '').strip()

    # If still no phone, return error
    if not phone_number:
        return JsonResponse({'status': False, 'message': "No parent's phone number provided."})

    # If student has no phone and a new one is provided, save it
    if not student.phone_number and phone_number:
        student.phone_number = phone_number
        student.save()

    try:
        # Format message
        message = f"Result for {student.admin.get_full_name()}\n"
        for result in results:
            total_score = result.test + result.exam
            grade = calculate_grade(total_score)
            message += f"{result.subject.name}: Test({result.test}) + Exam({result.exam}) = {total_score} ({grade})\n"

        # Initialize Twilio client
        client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)

        # Send SMS
        message = client.messages.create(
            body=message,
            from_=settings.TWILIO_PHONE_NUMBER,
            to=phone_number
        )

        logger.info(f"SMS Response: {message.sid}")  # Log the response

        return JsonResponse({
            'status': True,
            'message': 'Result sent successfully'
        })

    except Exception as e:
        logger.error(f"Error sending SMS: {str(e)}")  # Log any exceptions
        return JsonResponse({
            'status': False,
            'message': str(e)
        })

#Another newest view that has been added
def class_teacher_dashboard(request):
    role = str(getattr(request.user, 'user_type', ''))
    if role in ('2', '6'):
        staff, _ = Staff.objects.get_or_create(
            admin=request.user,
            defaults={'class_teacher': role == '6'},
        )
        if role == '6' and not staff.class_teacher:
            staff.class_teacher = True
            staff.save(update_fields=['class_teacher', 'updated_at'])
    else:
        messages.error(request, "Access denied. Please log in with a teacher account.")
        return redirect(get_user_home_url(request.user))
    if not staff.class_teacher:
        messages.error(request, "You are not authorized to access this page")
        return redirect('staff_home')

    course = staff.course
    students = Student.objects.filter(course=course).select_related('admin').order_by(
        'admin__first_name', 'admin__last_name', 'admin__third_name'
    )
    total_students = students.count()
    total_subjects = Subject.objects.filter(course=course).count()
    
    context = {
        'page_title': f'Class Teacher Dashboard - {staff.admin.get_full_name()}',
        'total_students': total_students,
        'total_subjects': total_subjects,
        'students': students,
        'course': course
    }
    return render(request, 'staff_template/class_teacher_dashboard.html', context)

def view_class_students(request):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        messages.error(request, "You are not authorized to access this page")
        return redirect('staff_home')

    students = Student.objects.filter(course=staff.course).select_related('admin').order_by(
        'admin__first_name', 'admin__last_name', 'admin__third_name'
    )
    context = {
        'students': students,
        'page_title': 'Class Students'
    }
    return render(request, 'staff_template/view_class_students.html', context)


def print_subject_student_lists(request):
    staff = get_object_or_404(Staff, admin=request.user)
    subjects = Subject.objects.filter(staff=staff).select_related(
        'course').order_by('course__name', 'name')
    subject_rosters = [
        {
            'subject': subject,
            'students': Student.objects.filter(
                course=subject.course
            ).select_related('admin').order_by(
                'admin__first_name', 'admin__last_name', 'admin__third_name'),
        }
        for subject in subjects
    ]
    return render(request, 'staff_template/print_subject_student_lists.html', {
        'subject_rosters': subject_rosters,
        'staff': staff,
        'page_title': 'Student Lists by Subject',
    })


@csrf_exempt
def send_class_results_sms(request):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        if request.method == 'GET':
            messages.error(request, 'You are not authorized to access this page')
            return redirect('staff_home')
        return JsonResponse({
            'status': False,
            'message': 'Unauthorized access'
        })

    if request.method not in ('GET', 'POST'):
        return JsonResponse({'status': False, 'message': 'Method not allowed'}, status=405)

    try:
        students = Student.objects.filter(course=staff.course)
        success_count = 0
        failure_count = 0

        if not settings.TWILIO_ACCOUNT_SID or not settings.TWILIO_AUTH_TOKEN or not settings.TWILIO_PHONE_NUMBER:
            raise ValueError('Twilio SMS configuration is not set up.')

        for student in students:
            results = StudentResult.objects.filter(student=student)
            if not results.exists():
                continue

            message = f"Dear Parent/Guardian,\nResults for {student.admin.get_full_name()}:\n"
            for result in results:
                total_score = result.test + result.exam
                grade = calculate_grade(total_score)
                message += f"\n{result.subject.name}:\nTest: {result.test}\nExam: {result.exam}\nTotal: {total_score}\nGrade: {grade}\n"

            phone_number = (student.phone_number or '').strip()
            if not phone_number:
                failure_count += 1
                continue

            if not phone_number.startswith('+'):
                phone_number = '+234' + phone_number.lstrip('0')

            sms = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
            sent_message = sms.messages.create(
                body=message,
                from_=settings.TWILIO_PHONE_NUMBER,
                to=phone_number
            )

            SMSLog.objects.create(
                student=student,
                staff=staff,
                message=message,
                status=bool(sent_message.sid)
            )
            success_count += 1

        if request.method == 'GET':
            messages.success(request, f'Successfully sent {success_count} messages. Failed: {failure_count}')
            return redirect('view_class_students')

        return JsonResponse({
            'status': True,
            'message': f'Successfully sent {success_count} messages. Failed: {failure_count}'
        })
    except Exception as e:
        if request.method == 'GET':
            messages.error(request, str(e))
            return redirect('view_class_students')
        return JsonResponse({
            'status': False,
            'message': str(e)
        })

def view_individual_results(request):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        messages.error(request, "You are not authorized to access this page")
        return redirect('staff_home')

    students = Student.objects.filter(course=staff.course)
    context = {
        'students': students,
        'page_title': 'View Individual Results'
    }
    return render(request, 'staff_template/view_individual_results.html', context)

def view_student_result(request, student_id):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        messages.error(request, "You are not authorized to access this page")
        return redirect('staff_home')

    student = get_object_or_404(Student, id=student_id)
    results = StudentResult.objects.filter(student=student)
    
    # Calculate grades for each result
    for result in results:
        total_score = result.test + result.exam
        result.grade = calculate_grade(total_score)
    
    context = {
        'student': student,
        'results': results,
        'staff': staff,
        'current_year': datetime.now().year,
        'page_title': f'Results for {student.admin.get_full_name()}'
    }
    return render(request, 'staff_template/view_student_result.html', context)

def preview_student_result(request, student_id):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        return HttpResponse('Unauthorized', status=403)

    student = get_object_or_404(Student, id=student_id)
    results = StudentResult.objects.filter(student=student)
    for result in results:
        result.grade = calculate_grade(result.test + result.exam)

    context = {
        'student': student,
        'results': results,
        'staff': staff,
        'current_year': datetime.now().year,
        'page_title': f'Preview Results for {student.admin.get_full_name()}',
    }
    return render(request, 'staff_template/view_student_result.html', context)

def download_student_result(request, student_id):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        return HttpResponse('Unauthorized', status=403)

    student = get_object_or_404(Student, id=student_id)
    results = StudentResult.objects.filter(student=student)
    teacher_comment = request.GET.get('comment', '')
    
    # Create PDF
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{student.admin.get_full_name()}_result.pdf"'
    
    doc = SimpleDocTemplate(response, pagesize=letter)
    elements = []
    styles = getSampleStyleSheet()
    
    # School Logo and Name
    logo_candidates = [
        os.path.join(settings.STATIC_ROOT, 'img', 'logo.png'),
        os.path.join(settings.BASE_DIR, 'static', 'img', 'logo.png'),
        os.path.join(settings.BASE_DIR, 'main_app', 'static', 'img', 'logo.png'),
        os.path.join(settings.STATIC_ROOT, 'img', 'logo.jpeg'),
        os.path.join(settings.BASE_DIR, 'static', 'img', 'logo.jpeg'),
        os.path.join(settings.BASE_DIR, 'main_app', 'static', 'img', 'logo.jpeg'),
    ]
    logo_path = next((p for p in logo_candidates if os.path.exists(p)), None)
    if logo_path:
        logo = Image(logo_path, width=1*inch, height=1*inch)
        logo.hAlign = 'CENTER'
        elements.append(logo)
        elements.append(Spacer(1, 8))

    school_style = ParagraphStyle(
        'SchoolStyle',
        parent=styles['Heading1'],
        fontSize=16,
        alignment=1,
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        'SchoolSubtitleStyle',
        parent=styles['Normal'],
        fontSize=10,
        alignment=1,
        textColor=colors.HexColor('#555555'),
        spaceAfter=2,
    )
    elements.append(Paragraph("JUBA ADVENTIST SECONDARY SCHOOL (JASS)", school_style))
    elements.append(Paragraph("Seventh-day Round About, Juba, South Sudan", subtitle_style))
    elements.append(Paragraph("Phone: +211 923 580 078", subtitle_style))
    elements.append(Spacer(1, 16))
    
    # Student Info
    student_info = [
        ["Student Name:", student.admin.get_full_name()],
        ["Class:", student.course.name],
        ["Academic Year:", datetime.now().year],
        ["Class Teacher:", staff.admin.get_full_name()]
    ]
    
    # Create table for student info
    info_table = Table(student_info, colWidths=[2*inch, 4*inch])
    info_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 12),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 20))
    
    # Results Table
    result_data = [['Subject', 'Test', 'Exam', 'Total', 'Grade']]
    for result in results:
        total_score = result.test + result.exam
        grade = calculate_grade(total_score)
        result_data.append([
            result.subject.name,
            str(result.test),
            str(result.exam),
            str(total_score),
            grade
        ])
    
    result_table = Table(result_data, colWidths=[2*inch, 1*inch, 1*inch, 1*inch, 1*inch])
    result_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 1, colors.black)
    ]))
    elements.append(result_table)
    
    # Class Teacher's Comment
    elements.append(Spacer(1, 20))
    comment_style = ParagraphStyle(
        'CommentStyle',
        parent=styles['Normal'],
        fontSize=12,
        leading=14
    )
    elements.append(Paragraph("Class Teacher's Comment:", styles['Heading2']))
    elements.append(Paragraph(teacher_comment or "No comment provided.", comment_style))
    
    # Build PDF with centered school logo watermark on every page
    def _draw_logo_watermark(canvas, doc_obj):
        if logo_path and os.path.exists(logo_path):
            canvas.saveState()
            try:
                canvas.setFillAlpha(0.08)
            except Exception:
                pass
            page_w, page_h = letter
            wm_size = 4.2 * inch
            canvas.drawImage(
                logo_path,
                (page_w - wm_size) / 2.0,
                (page_h - wm_size) / 2.0,
                width=wm_size,
                height=wm_size,
                preserveAspectRatio=True,
                mask='auto',
            )
            canvas.restoreState()

    doc.build(
        elements,
        onFirstPage=_draw_logo_watermark,
        onLaterPages=_draw_logo_watermark,
    )
    return response



def class_teacher_messages(request):
    """Class teacher can view and reply to student messages."""
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        messages.error(request, "You are not authorized to access this page")
        return redirect('staff_home')

    if request.method == 'POST':
        message_text = request.POST.get('message', '')
        student_user_id = request.POST.get('student_user_id')
        parent_id = request.POST.get('parent_message', None)

        if not message_text.strip():
            messages.error(request, "Reply cannot be empty")
            return redirect(reverse('class_teacher_messages'))

        try:
            student_user = CustomUser.objects.get(id=student_user_id)
        except CustomUser.DoesNotExist:
            messages.error(request, "Student not found")
            return redirect(reverse('class_teacher_messages'))

        parent_msg = None
        if parent_id:
            try:
                parent_msg = StudentMessage.objects.get(id=parent_id)
            except StudentMessage.DoesNotExist:
                pass

        # Determine subject from parent message or use default
        subject = parent_msg.subject if parent_msg else 'Reply from Class Teacher'

        StudentMessage.objects.create(
            sender=request.user,
            receiver=student_user,
            subject=subject,
            message=message_text,
            parent_message=parent_msg
        )
        messages.success(request, f"Reply sent to {student_user.get_full_name()}")
        return redirect(reverse('class_teacher_messages'))

    # Get all students in this class
    students_in_class = Student.objects.filter(course=staff.course)
    student_users = CustomUser.objects.filter(
        id__in=students_in_class.values_list('admin_id', flat=True)
    )

    # Get all messages for this class teacher (received + sent)
    all_messages = StudentMessage.objects.filter(
        Q(receiver=request.user) | Q(sender=request.user)
    ).order_by('-created_at')

    # Mark received messages as read
    all_messages.filter(receiver=request.user, is_read=False).update(is_read=True)

    # Group messages by student (conversation threads)
    conversations = {}
    for msg in all_messages:
        # Determine the other party (the student)
        other_user = msg.sender if msg.sender != request.user else msg.receiver
        if other_user.id not in conversations:
            conversations[other_user.id] = {
                'student': other_user,
                'messages': [],
                'unread_count': 0,
                'latest_message': msg
            }
        conversations[other_user.id]['messages'].append(msg)
        if msg.receiver == request.user and not msg.is_read:
            conversations[other_user.id]['unread_count'] += 1

    # Count total unread
    unread_count = StudentMessage.objects.filter(receiver=request.user, is_read=False).count()

    # Get selected conversation if any
    selected_student_id = request.GET.get('student_id')
    selected_conversation = None
    selected_student = None
    if selected_student_id:
        try:
            selected_student = CustomUser.objects.get(id=selected_student_id)
            selected_conversation = StudentMessage.objects.filter(
                Q(sender=request.user, receiver=selected_student) |
                Q(receiver=request.user, sender=selected_student)
            ).order_by('created_at')
            # Mark these as read
            selected_conversation.filter(receiver=request.user, is_read=False).update(is_read=True)
        except CustomUser.DoesNotExist:
            pass

    context = {
        'conversations': conversations,
        'selected_conversation': selected_conversation,
        'selected_student': selected_student,
        'unread_count': unread_count,
        'page_title': 'Class Messages'
    }
    return render(request, "staff_template/class_teacher_messages.html", context)


def staff_attendance_checkin(request):
    """Allow teachers to check in / check out daily and trigger AI admin notifications."""
    staff = get_object_or_404(Staff, admin=request.user)
    today = timezone.localdate()
    now_time = timezone.localtime().time().replace(microsecond=0)
    today_record = TeacherAttendance.objects.filter(staff=staff, date=today).first()

    if request.method == 'POST':
        action = request.POST.get('action', 'checkin')
        notes = request.POST.get('notes', '').strip()

        if action == 'checkin':
            status = 'LATE' if now_time > TEACHER_LATE_CUTOFF else 'PRESENT'
            if today_record and today_record.check_in_time:
                messages.info(request, f"You already checked in today at {today_record.check_in_time.strftime('%H:%M')}.")
            else:
                TeacherAttendance.objects.update_or_create(
                    staff=staff,
                    date=today,
                    defaults={
                        'status': status,
                        'check_in_time': now_time,
                        'source': 'SELF_CHECKIN',
                        'notes': notes,
                    },
                )
                analyze_teacher_attendance(staff, reference_date=today, create_alerts=True)
                if status == 'LATE':
                    messages.warning(
                        request,
                        f"Checked in at {now_time.strftime('%H:%M')} (Late — cutoff is {TEACHER_LATE_CUTOFF.strftime('%H:%M')}). Admin has been notified.",
                    )
                else:
                    messages.success(request, f"Checked in successfully at {now_time.strftime('%H:%M')}.")
        elif action == 'checkout':
            if today_record:
                today_record.check_out_time = now_time
                if notes:
                    today_record.notes = notes
                today_record.save(update_fields=['check_out_time', 'notes', 'updated_at'])
                messages.success(request, f"Checked out successfully at {now_time.strftime('%H:%M')}.")
            else:
                messages.error(request, "Please check in before checking out.")

        next_url = request.POST.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('staff_attendance_checkin')

    history = TeacherAttendance.objects.filter(staff=staff).order_by('-date')[:30]
    profile = analyze_teacher_attendance(staff, reference_date=today, create_alerts=False)
    context = {
        'page_title': 'My Attendance Check-In',
        'today': today,
        'today_record': today_record,
        'history': history,
        'profile': profile,
        'late_cutoff': TEACHER_LATE_CUTOFF.strftime('%H:%M'),
    }
    return render(request, 'staff_template/staff_attendance_checkin.html', context)


def staff_assignments(request):
    """Subject Teachers & Class Teachers create and manage Google Classroom assignments."""
    staff = get_object_or_404(Staff, admin=request.user)
    form = AssignmentForm(request.POST or None, request.FILES or None, staff=staff)
    if request.method == 'POST':
        if form.is_valid():
            assignment = form.save(commit=False)
            assignment.staff = staff
            assignment.save()
            # Notify students in that class
            for stu in Student.objects.filter(course=assignment.subject.course):
                NotificationStudent.objects.create(
                    student=stu,
                    message=f"New assignment posted in {assignment.subject.name}: '{assignment.title}' (Due {assignment.due_date.strftime('%b %d, %Y')}).",
                )
            messages.success(request, f"Assignment '{assignment.title}' published for {assignment.subject.name}.")
            return redirect('staff_assignments')
        messages.error(request, "Please check the assignment form fields.")

    assignments_qs = Assignment.objects.filter(staff=staff).select_related('subject', 'subject__course')
    assignment_rows = []
    for item in assignments_qs:
        total_students = Student.objects.filter(course=item.subject.course).count()
        subs = list(AssignmentSubmission.objects.filter(assignment=item))
        turned_in = sum(1 for s in subs if s.status in ("TURNED_IN", "LATE"))
        graded = sum(1 for s in subs if s.status == "GRADED")
        assigned_pending = max(0, total_students - turned_in - graded)
        assignment_rows.append({
            "assignment": item,
            "total_students": total_students,
            "turned_in": turned_in,
            "graded": graded,
            "pending": assigned_pending,
        })

    context = {
        'page_title': 'Classroom Assignments & Assessments',
        'form': form,
        'assignment_rows': assignment_rows,
    }
    return render(request, 'staff_template/staff_assignments.html', context)


def staff_assignment_submissions(request, assignment_id):
    """Google Classroom-style submission review & grading hub for teachers."""
    staff = get_object_or_404(Staff, admin=request.user)
    assignment = get_object_or_404(
        Assignment.objects.select_related('subject', 'subject__course'),
        id=assignment_id,
        staff=staff,
    )
    today = timezone.localdate()

    if request.method == "POST":
        action = request.POST.get("action", "")

        if action == "class_comment":
            body = request.POST.get("body", "").strip()
            if body:
                AssignmentComment.objects.create(
                    assignment=assignment,
                    submission=None,
                    author=request.user,
                    body=body,
                )
                messages.success(request, "Class announcement/comment posted.")
            return redirect("staff_assignment_submissions", assignment_id=assignment.id)

        if action == "private_comment":
            sub_id = request.POST.get("submission_id")
            body = request.POST.get("body", "").strip()
            sub = get_object_or_404(AssignmentSubmission, id=sub_id, assignment=assignment)
            if body:
                AssignmentComment.objects.filter(
                    submission=sub, is_read_by_recipient=False
                ).exclude(author=request.user).update(is_read_by_recipient=True)
                AssignmentComment.objects.create(
                    assignment=assignment,
                    submission=sub,
                    author=request.user,
                    body=body,
                    is_read_by_recipient=False,
                )
                messages.success(request, f"Private message sent to {sub.student.admin.get_full_name()}.")
            return redirect("staff_assignment_submissions", assignment_id=assignment.id)

        if action in ("grade", "return_revision"):
            sub_id = request.POST.get("submission_id")
            sub = get_object_or_404(AssignmentSubmission, id=sub_id, assignment=assignment)
            feedback_text = request.POST.get("teacher_feedback", "").strip()
            score_raw = request.POST.get("score", "").strip()

            if action == "grade":
                try:
                    score_val = float(score_raw)
                    if score_val < 0 or score_val > assignment.max_score:
                        messages.error(request, f"Score must be between 0 and {assignment.max_score}.")
                        return redirect("staff_assignment_submissions", assignment_id=assignment.id)
                except ValueError:
                    messages.error(request, "Please enter a valid numeric score.")
                    return redirect("staff_assignment_submissions", assignment_id=assignment.id)
                sub.score = score_val
                sub.teacher_feedback = feedback_text
                sub.status = "GRADED"
                sub.graded_by = request.user
                sub.graded_at = timezone.now()
                sub.save()
                NotificationStudent.objects.create(
                    student=sub.student,
                    message=f"Your assignment '{assignment.title}' ({assignment.subject.name}) was graded: {score_val:.1f}/{assignment.max_score:.0f}.",
                )
                messages.success(request, f"Graded and returned {sub.student.admin.get_full_name()}'s work ({score_val:.1f}/{assignment.max_score:.0f}).")
            else:
                sub.teacher_feedback = feedback_text
                sub.status = "RETURNED"
                sub.graded_by = request.user
                sub.graded_at = timezone.now()
                sub.save()
                NotificationStudent.objects.create(
                    student=sub.student,
                    message=f"Your assignment '{assignment.title}' ({assignment.subject.name}) was returned for revision. Check teacher feedback.",
                )
                messages.info(request, f"Returned {sub.student.admin.get_full_name()}'s assignment for revision.")
            return redirect("staff_assignment_submissions", assignment_id=assignment.id)

    students = Student.objects.filter(course=assignment.subject.course).select_related("admin").order_by(
        "admin__first_name", "admin__last_name", "admin__third_name"
    )
    subs_by_student = {
        s.student_id: s
        for s in AssignmentSubmission.objects.filter(assignment=assignment).prefetch_related("private_comments__author")
    }

    student_rows = []
    stats = {"turned_in": 0, "graded": 0, "assigned": 0, "missing": 0}
    for stu in students:
        sub = subs_by_student.get(stu.id)
        if sub:
            state = sub.status
        else:
            state = "MISSING" if assignment.due_date < today else "ASSIGNED"

        if state in ("TURNED_IN", "LATE"):
            stats["turned_in"] += 1
        elif state == "GRADED":
            stats["graded"] += 1
        elif state == "MISSING":
            stats["missing"] += 1
        else:
            stats["assigned"] += 1

        student_rows.append({
            "student": stu,
            "submission": sub,
            "state": state,
            "private_comments": list(sub.private_comments.all()) if sub else [],
        })

    class_comments = AssignmentComment.objects.filter(
        assignment=assignment, submission__isnull=True
    ).select_related("author")

    context = {
        "page_title": f"Submissions — {assignment.title}",
        "assignment": assignment,
        "student_rows": student_rows,
        "stats": stats,
        "class_comments": class_comments,
    }
    return render(request, "staff_template/staff_assignment_submissions.html", context)


@require_POST
def staff_delete_assignment(request, assignment_id):
    staff = get_object_or_404(Staff, admin=request.user)
    assignment = get_object_or_404(Assignment, id=assignment_id, staff=staff)
    assignment.delete()
    messages.success(request, "Assignment deleted.")
    return redirect('staff_assignments')


def class_teacher_welfare(request):
    """Class Teachers record and follow up on student welfare & conduct cases."""
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        messages.error(request, "Only Class Teachers can access Student Welfare records.")
        return redirect('staff_home')

    form = StudentWelfareForm(request.POST or None, course=staff.course)
    if request.method == 'POST':
        if form.is_valid():
            record = form.save(commit=False)
            record.recorded_by = staff
            record.save()
            messages.success(request, f"Welfare record logged for {record.student.admin.get_full_name()}.")
            return redirect('class_teacher_welfare')
        messages.error(request, "Please correct the welfare form errors.")

    records = StudentWelfareRecord.objects.filter(
        student__course=staff.course
    ).select_related('student__admin', 'recorded_by__admin')
    context = {
        'page_title': f'Student Welfare — {staff.course.name if staff.course else "Class"}',
        'form': form,
        'records': records,
        'course': staff.course,
    }
    return render(request, 'staff_template/class_teacher_welfare.html', context)


@require_POST
def class_teacher_update_welfare_status(request, record_id):
    staff = get_object_or_404(Staff, admin=request.user)
    if not staff.class_teacher:
        return redirect('staff_home')
    record = get_object_or_404(StudentWelfareRecord, id=record_id, student__course=staff.course)
    new_status = request.POST.get('status', '').upper()
    if new_status in {c[0] for c in StudentWelfareRecord.STATUS_CHOICES}:
        record.status = new_status
        action_taken = request.POST.get('action_taken', '').strip()
        if action_taken:
            record.action_taken = action_taken
        record.save()
        messages.success(request, "Welfare case updated.")
    return redirect('class_teacher_welfare')


def staff_performance_feedback(request):
    """Teachers view performance feedback from Principal/DOS and submit responses."""
    staff = get_object_or_404(Staff, admin=request.user)
    if request.method == 'POST':
        feedback_id = request.POST.get('feedback_id')
        response_text = request.POST.get('teacher_response', '').strip()
        perf = get_object_or_404(TeacherPerformanceFeedback, id=feedback_id, staff=staff)
        perf.teacher_response = response_text
        perf.acknowledged_by_teacher = True
        perf.acknowledged_at = timezone.now()
        perf.save(update_fields=['teacher_response', 'acknowledged_by_teacher', 'acknowledged_at', 'updated_at'])
        messages.success(request, "Your acknowledgement and response have been recorded.")
        return redirect('staff_performance_feedback')

    feedbacks = TeacherPerformanceFeedback.objects.filter(staff=staff).select_related(
        'reviewer', 'session'
    )
    avg_rating = (
        round(sum(f.rating for f in feedbacks) / len(feedbacks), 1)
        if feedbacks else None
    )
    context = {
        'page_title': 'My Performance Feedback',
        'feedbacks': feedbacks,
        'avg_rating': avg_rating,
    }
    return render(request, 'staff_template/staff_performance_feedback.html', context)
