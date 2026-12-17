from django.utils.deprecation import MiddlewareMixin
from django.urls import reverse
from django.shortcuts import redirect


ROLE_HOME_URLS = {
    '1': 'admin_home',
    '2': 'staff_home',
    '3': 'student_home',
    '4': 'dos_home',
    '5': 'bursar_home',
    '6': 'class_teacher_dashboard',
    '7': 'parent_guardian_portal',
}

# Student-affairs views in hod_views that belong STRICTLY to DOS, Class Teachers,
# and Subject Teachers — NOT Principal / Administrator (who handles Staff affairs only).
ADMIN_BLOCKED_STUDENT_HOD_VIEWS = {
    'add_student',
    'manage_student',
    'edit_student',
    'delete_student',
    'print_student_list',
    'view_student_leave',
    'student_feedback_message',
    'admin_notify_student',
    'send_student_notification',
    'admin_view_attendance',
    'get_admin_attendance',
    'admin_attendance_audit',
    'scan_attendance_anomalies',
    'review_attendance_anomaly',
}

# Student-affairs and academic-structure views in hod_views accessible to DOS ('4').
# Staff-affairs views (add_staff, manage_staff, edit_staff, delete_staff, print_staff_list,
# manage_class_teachers, teacher_performance_feedback, record_teacher_attendance,
# view_staff_leave, staff_feedback_message, admin_notify_staff) belong to Admin ('1') ONLY.
DOS_ALLOWED_HOD_VIEWS = {
    'add_student',
    'manage_student',
    'edit_student',
    'delete_student',
    'print_student_list',
    'view_student_leave',
    'student_feedback_message',
    'admin_notify_student',
    'send_student_notification',
    'add_course',
    'manage_course',
    'edit_course',
    'delete_course',
    'add_subject',
    'manage_subject',
    'edit_subject',
    'delete_subject',
    'add_session',
    'manage_session',
    'edit_session',
    'delete_session',
    'check_email_availability',
    'admin_view_attendance',
    'get_admin_attendance',
    'admin_attendance_audit',
    'scan_attendance_anomalies',
    'review_attendance_anomaly',
    'admin_ai_attendance_dashboard',
    'run_ai_attendance_scan_view',
    'mark_ai_notification_read',
    'resolve_ai_notification',
    'mark_all_ai_notifications_read',
}

# Student-affairs views in hod_views accessible to Class Teachers ('6') and Subject Teachers ('2').
TEACHER_ALLOWED_HOD_VIEWS = {
    'view_student_leave',
    'student_feedback_message',
    'admin_notify_student',
    'send_student_notification',
    'print_student_list',
}


def get_user_home_url(user):
    role = str(getattr(user, 'user_type', ''))
    return reverse(ROLE_HOME_URLS.get(role, 'login_page'))


class LoginCheckMiddleWare(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        modulename = view_func.__module__
        view_name = view_func.__name__

        # Standalone Student Attendance Check-In Portal & Reception Desk Kiosk (+ AI Concierge):
        # always accessible directly without bouncing to role dashboards.
        if modulename == 'main_app.views' and view_name in (
            'public_attendance_checkin',
            'reception_attendance_kiosk',
            'reception_ai_chat',
        ):
            return None

        # If anyone other than an authenticated Student opens /student/attendance/checkin/,
        # send them to the standalone Student Check-In Portal preserving ?code=...
        user = request.user
        if modulename == 'main_app.student_views' and view_name == 'student_attendance_checkin':
            if not (user.is_authenticated and str(getattr(user, 'user_type', '')) == '3'):
                code_param = request.GET.get('code', '').strip()
                target = reverse('public_attendance_checkin')
                if code_param:
                    target = f"{target}?code={code_param}"
                return redirect(target)

        if user.is_authenticated:
            role = str(getattr(user, 'user_type', ''))
            if role == '1':  # Principal / Administrator (Staff Affairs & Institutional Control ONLY)
                if modulename in ('main_app.student_views', 'main_app.staff_views', 'main_app.dos_views'):
                    return redirect(reverse('admin_home'))
                if modulename == 'main_app.hod_views' and view_func.__name__ in ADMIN_BLOCKED_STUDENT_HOD_VIEWS:
                    return redirect(reverse('admin_home'))
            elif role in ('2', '6'):  # Subject Teacher ('2') & Class Teacher ('6') (Student Affairs)
                if modulename in ('main_app.student_views', 'main_app.dos_views', 'main_app.bursar_views'):
                    return redirect(get_user_home_url(user))
                if modulename == 'main_app.hod_views' and view_func.__name__ not in TEACHER_ALLOWED_HOD_VIEWS:
                    return redirect(get_user_home_url(user))
            elif role == '3':  # Student
                if modulename in (
                    'main_app.hod_views',
                    'main_app.staff_views',
                    'main_app.dos_views',
                    'main_app.bursar_views',
                ):
                    return redirect(reverse('student_home'))
            elif role == '4':  # Director of Studies (DOS) (Student Affairs & Academics ONLY)
                if modulename in (
                    'main_app.staff_views',
                    'main_app.student_views',
                    'main_app.bursar_views',
                ):
                    return redirect(reverse('dos_home'))
                if modulename == 'main_app.hod_views' and view_func.__name__ not in DOS_ALLOWED_HOD_VIEWS:
                    return redirect(reverse('dos_home'))
            elif role == '5':  # Bursar / Accountant
                if modulename in (
                    'main_app.hod_views',
                    'main_app.staff_views',
                    'main_app.student_views',
                    'main_app.dos_views',
                    'main_app.elearning_views',
                ):
                    return redirect(reverse('bursar_home'))
            elif role == '7':  # Parent / Guardian (read-only child monitoring)
                if modulename in (
                    'main_app.hod_views',
                    'main_app.staff_views',
                    'main_app.student_views',
                    'main_app.dos_views',
                    'main_app.bursar_views',
                ):
                    return redirect(reverse('parent_guardian_portal'))
            else:
                return redirect(reverse('login_page'))
        else:
            if (
                request.path == reverse('login_page')
                or modulename == 'django.contrib.auth.views'
                or request.path == reverse('user_login')
            ):
                pass
            else:
                return redirect(reverse('login_page'))
