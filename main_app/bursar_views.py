from decimal import Decimal
import uuid

from django.contrib import messages
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import BursarForm, FeePaymentForm, FeeStructureForm
from .models import Bursar, Course, FeePayment, FeeStructure, Session, Student


REPORT_CATEGORY_FILTERS = [
    ("ALL", "All Fee Categories (General Report)"),
    ("TUITION", "School / Tuition Fees"),
    ("UNIFORM_ALL", "All Uniform Fees (Class + Sports)"),
    ("UNIFORM_CLASS", "Uniform Fee — Class Uniform"),
    ("UNIFORM_SPORTS", "Uniform Fee — Sports Uniform"),
    ("DEVELOPMENT", "Development Fee"),
    ("SPORTS", "Sports Fee"),
    ("OTHER", "Other Fee"),
]

REPORT_CATEGORY_LABELS = dict(REPORT_CATEGORY_FILTERS)
VALID_FEE_CATEGORIES = {code for code, _ in FeeStructure.FEE_CATEGORY_CHOICES}


def _resolve_category_codes(category_filter):
    """Translate a report/page category filter key into FeeStructure category codes or None."""
    if not category_filter or category_filter == "ALL":
        return None
    if category_filter == "UNIFORM_ALL":
        return list(FeeStructure.UNIFORM_SUBCATEGORIES)
    if category_filter in VALID_FEE_CATEGORIES:
        return [category_filter]
    return None


def _generate_receipt_number():
    year = timezone.localdate().year
    prefix = f"JASS-{year}-"
    count = FeePayment.objects.filter(receipt_number__startswith=prefix).count() + 1
    candidate = f"{prefix}{count:04d}"
    while FeePayment.objects.filter(receipt_number=candidate).exists():
        candidate = f"{prefix}{uuid.uuid4().hex[:6].upper()}"
    return candidate


def _compute_student_fee_ledger(
    category_filter=None,
    course_id=None,
    session_id=None,
    currency=None,
):
    """Return per-student fee summary dicts and totals, optionally filtered by fee category, class, term, or currency."""
    category_codes = _resolve_category_codes(category_filter)

    structures_qs = FeeStructure.objects.select_related("course", "session")
    payments_qs = FeePayment.objects.select_related(
        "student__admin", "student__course", "fee_structure", "session", "recorded_by"
    )
    students_qs = Student.objects.select_related("admin", "course", "session").order_by(
        "course__name", "admin__first_name", "admin__last_name", "admin__third_name"
    )

    if category_codes:
        structures_qs = structures_qs.filter(fee_category__in=category_codes)
        payments_qs = payments_qs.filter(fee_category__in=category_codes)
    if course_id:
        structures_qs = structures_qs.filter(course_id=course_id)
        payments_qs = payments_qs.filter(student__course_id=course_id)
        students_qs = students_qs.filter(course_id=course_id)
    if session_id:
        structures_qs = structures_qs.filter(session_id=session_id)
        payments_qs = payments_qs.filter(session_id=session_id)
    if currency in ("SSP", "USD"):
        structures_qs = structures_qs.filter(currency=currency)
        payments_qs = payments_qs.filter(currency=currency)

    structures_by_course = {}
    for fs in structures_qs:
        structures_by_course.setdefault(fs.course_id, Decimal("0.00"))
        structures_by_course[fs.course_id] += fs.amount

    payments_by_student = {}
    for row in payments_qs.values("student_id").annotate(total=Sum("amount_paid")):
        payments_by_student[row["student_id"]] = row["total"] or Decimal("0.00")

    ledger = []
    total_expected = Decimal("0.00")
    total_collected = Decimal("0.00")

    for student in students_qs:
        expected = structures_by_course.get(student.course_id, Decimal("0.00"))
        paid = payments_by_student.get(student.id, Decimal("0.00"))
        balance = max(Decimal("0.00"), expected - paid)
        if expected <= 0:
            status = "PAID" if paid > 0 else "NO_FEE_SET"
        elif balance == 0:
            status = "PAID"
        elif paid > 0:
            status = "PARTIAL"
        else:
            status = "UNPAID"

        total_expected += expected
        total_collected += paid
        ledger.append({
            "student": student,
            "expected": expected,
            "paid": paid,
            "balance": balance,
            "status": status,
        })

    total_outstanding = max(Decimal("0.00"), total_expected - total_collected)
    collection_rate = (
        round(float(total_collected / total_expected) * 100.0, 1)
        if total_expected > 0
        else 0.0
    )
    return {
        "ledger": ledger,
        "total_expected": total_expected,
        "total_collected": total_collected,
        "total_outstanding": total_outstanding,
        "collection_rate": collection_rate,
        "structures_qs": structures_qs,
        "payments_qs": payments_qs,
    }


def _compute_category_breakdown(course_id=None, session_id=None, currency=None):
    """Build financial totals per specific fee category (Tuition, Class Uniform, Sports Uniform, Development, Sports, Other)."""
    rows = []
    for code, label in FeeStructure.FEE_CATEGORY_CHOICES:
        cat_summary = _compute_student_fee_ledger(
            category_filter=code,
            course_id=course_id,
            session_id=session_id,
            currency=currency,
        )
        rows.append({
            "code": code,
            "label": label,
            "expected": cat_summary["total_expected"],
            "collected": cat_summary["total_collected"],
            "outstanding": cat_summary["total_outstanding"],
            "rate": cat_summary["collection_rate"],
            "payment_count": cat_summary["payments_qs"].count(),
            "structure_count": cat_summary["structures_qs"].count(),
        })
    return rows


def bursar_home(request):
    selected_category = request.GET.get("category", "ALL")
    if selected_category not in REPORT_CATEGORY_LABELS:
        selected_category = "ALL"
    selected_session_id = request.GET.get("session", "").strip()
    selected_currency = request.GET.get("currency", "ALL").strip().upper()
    if selected_currency not in ("ALL", "SSP", "USD"):
        selected_currency = "ALL"

    session_id_int = int(selected_session_id) if selected_session_id.isdigit() else None
    currency_param = selected_currency if selected_currency in ("SSP", "USD") else None

    summary = _compute_student_fee_ledger(
        category_filter=selected_category,
        session_id=session_id_int,
        currency=currency_param,
    )
    filtered_payments_qs = summary["payments_qs"]
    recent_payments = filtered_payments_qs[:10]

    method_totals = []
    method_labels = dict(FeePayment.PAYMENT_METHODS)
    for code, label in method_labels.items():
        amt = (
            filtered_payments_qs.filter(payment_method=code).aggregate(total=Sum("amount_paid"))[
                "total"
            ]
            or Decimal("0.00")
        )
        method_totals.append({"code": code, "label": label, "amount": float(amt)})

    category_breakdown = _compute_category_breakdown(
        session_id=session_id_int,
        currency=currency_param,
    )

    # Original SGS Enterprise color palette for charts
    sgs_palette = [
        "#14243A",  # Primary Navy
        "#14B8A6",  # Accent Teal
        "#16A34A",  # Success Green
        "#3B82F6",  # Info Blue
        "#F59E0B",  # Warning Amber
        "#64748B",  # Secondary Slate
    ]
    short_cat_labels = {
        "TUITION": "Tuition",
        "UNIFORM_CLASS": "Class Uniform",
        "UNIFORM_SPORTS": "Sports Uniform",
        "DEVELOPMENT": "Development",
        "SPORTS": "Sports Fee",
        "OTHER": "Other",
    }

    total_cat_collected = sum((float(c["collected"]) for c in category_breakdown), 0.0)
    total_cat_expected = sum((float(c["expected"]) for c in category_breakdown), 0.0)
    category_summary_rows = []
    for idx, cb in enumerate(category_breakdown):
        col_val = float(cb["collected"])
        exp_val = float(cb["expected"])
        share_pct = (
            round((col_val / total_cat_collected) * 100.0, 1)
            if total_cat_collected > 0
            else (round((exp_val / total_cat_expected) * 100.0, 1) if total_cat_expected > 0 else 0.0)
        )
        category_summary_rows.append({
            **cb,
            "short_label": short_cat_labels.get(cb["code"], cb["label"]),
            "color": sgs_palette[idx % len(sgs_palette)],
            "share_pct": share_pct,
        })

    # Per-class overview with sparkline points based on payment progression
    class_overview = []
    for idx, course in enumerate(Course.objects.all()):
        rows = [r for r in summary["ledger"] if r["student"].course_id == course.id]
        exp = sum((r["expected"] for r in rows), Decimal("0.00"))
        col = sum((r["paid"] for r in rows), Decimal("0.00"))
        bal = max(Decimal("0.00"), exp - col)
        rate = round(float(col / exp) * 100.0, 1) if exp > 0 else 0.0
        paid_cnt = sum(1 for r in rows if r["status"] == "PAID")
        unpaid_cnt = sum(1 for r in rows if r["status"] == "UNPAID")
        unpaid_pct = round(100.0 - rate, 1) if exp > 0 else 0.0

        # Sparkline SVG polyline reflecting collection trajectory
        if rate >= 75:
            spark_points = "2,18 14,15 26,13 38,9 50,7 62,4"
            spark_color = "#16A34A"
        elif rate >= 40:
            spark_points = "2,18 14,16 26,14 38,15 50,11 62,9"
            spark_color = "#14B8A6"
        else:
            spark_points = "2,8 14,11 26,10 38,14 50,16 62,18"
            spark_color = "#EF4444"

        class_overview.append({
            "course": course,
            "student_count": len(rows),
            "expected": exp,
            "collected": col,
            "outstanding": bal,
            "rate": rate,
            "unpaid_pct": unpaid_pct,
            "paid_count": paid_cnt,
            "unpaid_count": unpaid_cnt,
            "color": sgs_palette[idx % len(sgs_palette)],
            "spark_points": spark_points,
            "spark_color": spark_color,
        })

    # Top 5 Students by payment completion % and total paid
    ranked_students = []
    for r in summary["ledger"]:
        pct = round(float(r["paid"] / r["expected"]) * 100.0, 1) if r["expected"] > 0 else (100.0 if r["paid"] > 0 else 0.0)
        if r["paid"] > 0 or r["expected"] > 0:
            ranked_students.append({
                "student": r["student"],
                "paid": r["paid"],
                "expected": r["expected"],
                "pct": min(100.0, pct),
                "status": r["status"],
            })
    ranked_students.sort(key=lambda x: (x["pct"], float(x["paid"])), reverse=True)
    top_students = ranked_students[:5]

    paid_students = sum(1 for row in summary["ledger"] if row["status"] == "PAID")
    partial_students = sum(1 for row in summary["ledger"] if row["status"] == "PARTIAL")
    unpaid_students = sum(1 for row in summary["ledger"] if row["status"] == "UNPAID")
    unpaid_rate = round(max(0.0, 100.0 - summary["collection_rate"]), 1) if summary["total_expected"] > 0 else 0.0

    bursar_chart_payload = {
        "category_donut": {
            "labels": [c["short_label"] for c in category_summary_rows],
            "values": [
                float(c["collected"]) if total_cat_collected > 0 else float(c["expected"])
                for c in category_summary_rows
            ],
            "colors": [c["color"] for c in category_summary_rows],
        },
        "category_bars": {
            "labels": [c["short_label"] for c in category_summary_rows[:5]],
            "rates": [c["rate"] for c in category_summary_rows[:5]],
            "colors": [c["color"] for c in category_summary_rows[:5]],
        },
        "class_donut": {
            "labels": [c["course"].name for c in class_overview],
            "values": [c["rate"] if c["rate"] > 0 else 1 for c in class_overview],
            "rates": [c["rate"] for c in class_overview],
            "colors": [c["color"] for c in class_overview],
        },
    }

    context = {
        "page_title": "Bursar / Accountant Dashboard",
        "total_expected": summary["total_expected"],
        "total_collected": summary["total_collected"],
        "total_outstanding": summary["total_outstanding"],
        "collection_rate": summary["collection_rate"],
        "unpaid_rate": unpaid_rate,
        "paid_students": paid_students,
        "partial_students": partial_students,
        "unpaid_students": unpaid_students,
        "total_students_count": len(summary["ledger"]),
        "structure_count": summary["structures_qs"].count(),
        "total_receipts": filtered_payments_qs.count(),
        "recent_payments": recent_payments,
        "method_totals": method_totals,
        "category_breakdown": category_summary_rows,
        "class_overview": class_overview,
        "top_students": top_students,
        "bursar_chart_payload": bursar_chart_payload,
        "all_sessions": Session.objects.all(),
        "category_filters": REPORT_CATEGORY_FILTERS,
        "selected_category": selected_category,
        "selected_category_label": REPORT_CATEGORY_LABELS[selected_category],
        "selected_session_id": selected_session_id,
        "selected_currency": selected_currency,
    }
    return render(request, "bursar_template/home_content.html", context)


def bursar_fee_structures(request):
    form = FeeStructureForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            fs = form.save()
            messages.success(
                request,
                f"Fee structure '{fs.title}' [{fs.get_fee_category_display()}] "
                f"({fs.currency} {fs.amount}) for {fs.course.name} saved.",
            )
            return redirect("bursar_fee_structures")
        messages.error(request, "Please correct the errors in the fee structure form.")

    selected_category = request.GET.get("category", "ALL")
    structures = FeeStructure.objects.select_related("course", "session").all()
    cat_codes = _resolve_category_codes(selected_category)
    if cat_codes:
        structures = structures.filter(fee_category__in=cat_codes)

    context = {
        "page_title": "School Fee Structures",
        "form": form,
        "structures": structures,
        "category_filters": REPORT_CATEGORY_FILTERS,
        "selected_category": selected_category,
    }
    return render(request, "bursar_template/fee_structures.html", context)


@require_POST
def bursar_delete_fee_structure(request, fee_id):
    fs = get_object_or_404(FeeStructure, id=fee_id)
    fs.delete()
    messages.success(request, "Fee structure deleted.")
    return redirect("bursar_fee_structures")


def bursar_payments(request):
    selected_category = request.GET.get("category", "ALL")
    form = FeePaymentForm(
        request.POST or None,
        initial={"payment_date": timezone.localdate()},
    )
    if request.method == "POST":
        if form.is_valid():
            payment = form.save(commit=False)
            payment.receipt_number = _generate_receipt_number()
            payment.recorded_by = request.user
            if payment.fee_structure:
                payment.fee_category = payment.fee_structure.fee_category
            elif not payment.fee_category:
                payment.fee_category = "TUITION"
            if not payment.currency:
                payment.currency = payment.fee_structure.currency if payment.fee_structure else "SSP"
            if not payment.session and payment.fee_structure:
                payment.session = payment.fee_structure.session
            elif not payment.session and payment.student.session:
                payment.session = payment.student.session
            payment.save()
            messages.success(
                request,
                f"Payment recorded for {payment.get_fee_category_display()}! "
                f"Receipt #{payment.receipt_number} issued for {payment.student.admin.get_full_name()}.",
            )
            return redirect("bursar_receipt", payment_id=payment.id)
        messages.error(request, "Please fix the errors in the payment form.")

    summary = _compute_student_fee_ledger(category_filter=selected_category)
    payments = summary["payments_qs"][:50]
    fee_structures_meta = {
        str(fs.id): {
            "course_id": str(fs.course_id),
            "category": fs.fee_category,
            "currency": fs.currency,
            "amount": f"{fs.amount:.2f}",
            "title": fs.title,
        }
        for fs in FeeStructure.objects.only("id", "course_id", "fee_category", "currency", "amount", "title")
    }
    student_courses = {
        str(st.id): str(st.course_id or "")
        for st in Student.objects.only("id", "course_id")
    }
    context = {
        "page_title": "Fee Payments & Student Balances",
        "form": form,
        "ledger": summary["ledger"],
        "payments": payments,
        "fee_structures_meta": fee_structures_meta,
        "student_courses": student_courses,
        "category_filters": REPORT_CATEGORY_FILTERS,
        "selected_category": selected_category,
        "selected_category_label": REPORT_CATEGORY_LABELS.get(selected_category, "All Fee Categories"),
    }
    return render(request, "bursar_template/payments.html", context)


def bursar_receipt(request, payment_id):
    payment = get_object_or_404(
        FeePayment.objects.select_related(
            "student__admin", "student__course", "fee_structure", "session", "recorded_by"
        ),
        id=payment_id,
    )
    # Specific category / item balance for what the student paid for
    cat_expected_qs = FeeStructure.objects.filter(
        course=payment.student.course,
        fee_category=payment.fee_category,
        currency=payment.currency,
    )
    if payment.session_id:
        session_scoped = cat_expected_qs.filter(session_id=payment.session_id)
        if session_scoped.exists():
            cat_expected_qs = session_scoped
    category_expected = cat_expected_qs.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

    cat_paid_qs = FeePayment.objects.filter(
        student=payment.student,
        fee_category=payment.fee_category,
        currency=payment.currency,
    )
    if payment.session_id:
        cat_paid_qs = cat_paid_qs.filter(session_id=payment.session_id)
    category_paid = cat_paid_qs.aggregate(total=Sum("amount_paid"))["total"] or Decimal("0.00")
    category_balance = max(Decimal("0.00"), category_expected - category_paid)

    # Overall student account balance (preserved for full context)
    expected = (
        FeeStructure.objects.filter(course=payment.student.course).aggregate(
            total=Sum("amount")
        )["total"]
        or Decimal("0.00")
    )
    total_paid = (
        FeePayment.objects.filter(student=payment.student).aggregate(
            total=Sum("amount_paid")
        )["total"]
        or Decimal("0.00")
    )
    balance_remaining = max(Decimal("0.00"), expected - total_paid)
    context = {
        "page_title": f"Official Receipt #{payment.receipt_number}",
        "payment": payment,
        "category_expected": category_expected,
        "category_paid": category_paid,
        "category_balance": category_balance,
        "expected": expected,
        "total_paid": total_paid,
        "balance_remaining": balance_remaining,
    }
    return render(request, "bursar_template/receipt.html", context)


def bursar_financial_reports(request):
    selected_category = request.GET.get("category", "ALL")
    if selected_category not in REPORT_CATEGORY_LABELS:
        selected_category = "ALL"

    selected_course_id = request.GET.get("course", "").strip()
    selected_session_id = request.GET.get("session", "").strip()
    selected_currency = request.GET.get("currency", "ALL").strip().upper()
    if selected_currency not in ("ALL", "SSP", "USD"):
        selected_currency = "ALL"

    course_id_int = int(selected_course_id) if selected_course_id.isdigit() else None
    session_id_int = int(selected_session_id) if selected_session_id.isdigit() else None
    currency_param = selected_currency if selected_currency in ("SSP", "USD") else None

    summary = _compute_student_fee_ledger(
        category_filter=selected_category,
        course_id=course_id_int,
        session_id=session_id_int,
        currency=currency_param,
    )

    courses_qs = Course.objects.all()
    if course_id_int:
        courses_qs = courses_qs.filter(id=course_id_int)

    class_reports = []
    for course in courses_qs:
        rows = [r for r in summary["ledger"] if r["student"].course_id == course.id]
        exp = sum((r["expected"] for r in rows), Decimal("0.00"))
        col = sum((r["paid"] for r in rows), Decimal("0.00"))
        bal = max(Decimal("0.00"), exp - col)
        rate = round(float(col / exp) * 100.0, 1) if exp > 0 else 0.0
        class_reports.append({
            "course": course,
            "student_count": len(rows),
            "expected": exp,
            "collected": col,
            "outstanding": bal,
            "rate": rate,
        })

    filtered_payments_qs = summary["payments_qs"]
    method_breakdown = []
    for code, label in FeePayment.PAYMENT_METHODS:
        qs = filtered_payments_qs.filter(payment_method=code)
        method_breakdown.append({
            "label": label,
            "count": qs.count(),
            "total": qs.aggregate(total=Sum("amount_paid"))["total"] or Decimal("0.00"),
        })

    category_breakdown = _compute_category_breakdown(
        course_id=course_id_int,
        session_id=session_id_int,
        currency=currency_param,
    )

    defaulters = [r for r in summary["ledger"] if r["balance"] > 0]
    billed_students_count = sum(1 for r in summary["ledger"] if r["expected"] > 0)
    unbilled_students_count = sum(1 for r in summary["ledger"] if r["expected"] <= 0)
    cleared_students_count = sum(1 for r in summary["ledger"] if r["status"] == "PAID")

    selected_course_obj = Course.objects.filter(id=course_id_int).first() if course_id_int else None
    selected_session_obj = Session.objects.filter(id=session_id_int).first() if session_id_int else None

    if selected_category == "ALL":
        report_title = "School Financial Summary Report"
    else:
        report_title = f"{REPORT_CATEGORY_LABELS[selected_category]} — Financial Report"

    subtitle_parts = [f"Category: {REPORT_CATEGORY_LABELS[selected_category]}"]
    if selected_course_obj:
        subtitle_parts.append(f"Class: {selected_course_obj.name}")
    if selected_session_obj:
        subtitle_parts.append(f"Term: {selected_session_obj}")
    if currency_param:
        subtitle_parts.append(f"Currency: {currency_param}")
    report_scope_subtitle = " · ".join(subtitle_parts)

    context = {
        "page_title": "Financial Reports",
        "generated_at": timezone.now(),
        "report_title": report_title,
        "report_scope_subtitle": report_scope_subtitle,
        "total_expected": summary["total_expected"],
        "total_collected": summary["total_collected"],
        "total_outstanding": summary["total_outstanding"],
        "collection_rate": summary["collection_rate"],
        "class_reports": class_reports,
        "category_breakdown": category_breakdown,
        "method_breakdown": method_breakdown,
        "defaulters": defaulters,
        "filtered_payments": filtered_payments_qs[:100],
        "has_fee_structures": summary["structures_qs"].exists(),
        "total_students_count": len(summary["ledger"]),
        "billed_students_count": billed_students_count,
        "unbilled_students_count": unbilled_students_count,
        "cleared_students_count": cleared_students_count,
        "category_filters": REPORT_CATEGORY_FILTERS,
        "selected_category": selected_category,
        "selected_category_label": REPORT_CATEGORY_LABELS[selected_category],
        "all_courses": Course.objects.all(),
        "all_sessions": Session.objects.all(),
        "selected_course_id": selected_course_id,
        "selected_session_id": selected_session_id,
        "selected_currency": selected_currency,
    }
    return render(request, "bursar_template/financial_reports.html", context)


def bursar_view_profile(request):
    bursar, _ = Bursar.objects.get_or_create(admin=request.user)
    form = BursarForm(request.POST or None, request.FILES or None, instance=bursar)
    if request.method == "POST":
        if form.is_valid():
            custom_user = bursar.admin
            password = form.cleaned_data.get("password") or None
            passport = request.FILES.get("profile_pic") or None
            if password:
                custom_user.set_password(password)
            if passport:
                custom_user.profile_pic = passport
            custom_user.first_name = form.cleaned_data.get("first_name")
            custom_user.last_name = form.cleaned_data.get("last_name")
            custom_user.third_name = (form.cleaned_data.get("third_name") or "").strip()
            custom_user.address = form.cleaned_data.get("address")
            custom_user.gender = form.cleaned_data.get("gender")
            custom_user.save()
            messages.success(request, "Bursar Profile Updated!")
            return redirect("bursar_view_profile")
        messages.error(request, "Invalid data provided.")
    return render(
        request,
        "bursar_template/bursar_view_profile.html",
        {"form": form, "page_title": "Bursar Profile"},
    )
