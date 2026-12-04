"""
Views for core models.

This module provides views for managing:
- Dashboard: Overview of all core models with KPIs and recent activity
- SystemUser: System-level users (MOE staff, consultants, administrators)
- SchoolStaff: School-level staff and their school assignments
- Utilities: PDF split and merge tools for admin staff
"""
import json
import logging
import re
import shutil
import uuid
import zipfile
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Prefetch, OuterRef, Subquery, ProtectedError
from django.template.loader import render_to_string
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.text import capfirst
try:
    from pypdf import PdfReader, PdfWriter
except ImportError:
    PdfReader = PdfWriter = None

# WeasyPrint is imported lazily inside the view that needs it: importing it at
# module load initializes GTK at Django startup (noisy GLib-GIO warnings on
# Windows) for a dependency only used when generating a report PDF.

from core.models import OrgSettings, SystemUser, SchoolStaff, SchoolStaffAssignment
from core.decorators import require_app_access
from core.emails import send_login_email_changed, send_test_email
from core.login_email import (
    ChangeLoginEmailForm,
    apply_login_email_change,
    login_email_change_blockers,
)
from core.forms import (
    SchoolStaffAssignmentForm,
    SchoolStaffEditForm,
    AssignSchoolStaffForm,
    AssignSystemUserForm,
    OrgSettingsForm,
    TestEmailForm,
    SystemUserEditForm,
    MyProfileForm,
)
from core.permissions import (
    filter_staff_for_user,
    can_view_staff,
    can_edit_staff,
    can_edit_staff_groups,
    can_create_staff_membership,
    can_edit_staff_membership,
    can_delete_staff_membership,
    can_access_system_users,
    can_edit_system_user,
    can_edit_system_user_groups,
    can_deactivate_system_user,
    can_manage_pending_users,
    is_system_account,
    can_edit_own_signature,
    get_own_profile,
    is_admins_group,
    is_school_admin,
    GROUP_ADMINS,
    GROUP_SCHOOL_STAFF,
    GROUP_TEACHERS,
    GROUP_SYSTEM_ADMINS,
    _in_group,
)
from collections import OrderedDict
from integrations.models import (
    EmisSchool,
    EmisClassLevel,
    EmisJobTitle,
    EmisWarehouseYear,
    EmisSubject,
    EmisTeacherQual,
    EmisMaritalStatus,
    EmisIsland,
    EmisTeacherStatus,
    EmisTeacherRegistrationStatus,
    EmisEducationLevel,
    EmisTeacherLinkType,
    EmisGender,
    EmisTeacherPdFocus,
    EmisTeacherPdFormat,
    EmisTeacherPdType,
    EmisNationality,
)

User = get_user_model()
logger = logging.getLogger(__name__)


PAGE_SIZE_OPTIONS = [10, 25, 50, 100]


def _summarize_permissions(perms_queryset):
    """
    Group permissions into action buckets (view/add/change/delete/other)
    and return a list of sections ready for templates, e.g.:

    [
      {"key": "view", "label": "View", "models": ["Staff", "School"]},
      {"key": "add", "label": "Add", "models": ["System User", "School Staff"]},
      ...
    ]
    """
    buckets = {
        "view": set(),
        "add": set(),
        "change": set(),
        "delete": set(),
        "other": set(),
    }

    # Preload content_type for efficiency
    perms = perms_queryset.select_related("content_type")

    for p in perms:
        codename = p.codename

        # Standard Django model perms: view/add/change/delete_*
        action_key = "other"
        for action in ("view", "add", "change", "delete"):
            if codename.startswith(f"{action}_"):
                action_key = action
                break

        # Use the model's verbose_name when available
        model_class = p.content_type.model_class()
        if model_class is not None:
            model_label = capfirst(model_class._meta.verbose_name)
        else:
            model_label = capfirst(p.content_type.model.replace("_", " "))

        buckets[action_key].add(model_label)

    labels = {
        "view": "View",
        "add": "Add",
        "change": "Change",
        "delete": "Delete",
        "other": "Other",
    }

    sections = []
    for key in ("view", "add", "change", "delete", "other"):
        models = sorted(buckets[key])
        if models:
            sections.append(
                {
                    "key": key,
                    "label": labels[key],
                    "models": models,
                }
            )
    return sections


@login_required
@require_app_access
def dashboard(request):
    """
    Main dashboard showing overview of all core models.

    Displays:
    - SchoolStaff KPIs (total, recent additions, unassigned, by role)
    - Schools KPIs (active schools)
    - Recent activity feed across all core models
    """
    from core import warehouse
    from teacher_registration import constants

    summary = warehouse.summary()
    staff_counts = summary["staff"]
    app_counts = {r["code"]: r["count"] for r in summary["applications"]["by_status"]}

    # Users by groups (count ALL users in these groups, not just SchoolStaff)
    admin_count = User.objects.filter(groups__name=GROUP_ADMINS).distinct().count()

    # --- SystemUser (MOE Staff) KPIs ---
    start_period = timezone.now() - timedelta(days=30)
    total_system_users = SystemUser.objects.count()
    system_users_added_recent = SystemUser.objects.filter(created_at__gte=start_period).count()

    # --- Recent activity: the newest records across every audited model ---
    detail_routes = {"school_staff": "core:staff_detail"}
    events = []
    for row in warehouse.recent_activity(limit=10):
        created_at, updated_at = row["created_at"], row["last_updated_at"]
        # auto_now and auto_now_add differ by microseconds on the first save
        updated = created_at and updated_at and updated_at - created_at > timedelta(seconds=1)
        route = detail_routes.get(row["record_type"])
        events.append(
            {
                "when": updated_at or created_at,
                "entity": f'{row["record_type"].replace("_", " ").capitalize()}: {row["label"]}',
                "action": "Updated" if updated else "Created",
                "by": row["last_updated_by"] or row["created_by"],
                "url": reverse(route, args=[row["record_id"]]) if route else None,
            }
        )

    # --- Applications tile (issue #128): applications in hand, grouped the way
    # project management asks about them. "In hand" is every application still
    # in progress, the same figure the KEMIS dashboard shows under that name,
    # and the breakdown rows always sum to it. Listed apart, below them: the
    # registered teachers, and applications in any other status if non-zero.
    # Registered is a count of teachers, not of approved applications: every
    # renewal is another approved application for the same teacher (issue #131).
    applications_breakdown = [
        {
            "label": "Being reviewed",
            "hint": "under review or ready for decision",
            "badge": "bg-app-under-review",
            "count": app_counts.get(constants.UNDER_REVIEW, 0) + app_counts.get(constants.READY_FOR_APPROVAL, 0),
        },
        {
            "label": "Not yet reviewed",
            "hint": "submitted",
            "badge": "bg-app-submitted",
            "count": app_counts.get(constants.SUBMITTED, 0),
        },
        {
            "label": "Incomplete",
            "hint": "draft",
            "badge": "bg-app-draft",
            "count": app_counts.get(constants.DRAFT, 0),
        },
    ]
    applications_in_hand = sum(app_counts.get(s, 0) for s in constants.IN_PROGRESS_STATUSES)
    applications_outside = [
        {
            "label": "Registered teachers",
            "hint": "currently approved",
            "badge": "bg-app-approved",
            "count": warehouse.staff_summary()["registered_teachers"],
        },
    ]
    applications_other = app_counts.get(constants.REJECTED, 0) + app_counts.get(constants.EXPIRED, 0)
    if applications_other:
        applications_outside.append(
            {
                "label": "Other applications",
                "hint": "rejected or expired",
                "badge": "bg-app-rejected",
                "count": applications_other,
            }
        )

    context = {
        "active": "dashboard",
        "applications_in_hand": applications_in_hand,
        "applications_breakdown": applications_breakdown,
        "applications_outside": applications_outside,
        # User KPIs
        "admin_count": admin_count,
        "staff_teacher_count": staff_counts["teaching"],
        # SystemUser (MOE Staff) KPIs
        "total_system_users": total_system_users,
        "system_users_added_recent": system_users_added_recent,
        # Schools KPIs
        "active_schools": summary["active_schools"],
        # Pending Registrations KPIs (same statuses as the Pending Registrations list)
        "pending_reg_total": sum(app_counts.get(s, 0) for s in constants.PENDING_LIST_STATUSES),
        "pending_reg_draft": app_counts.get(constants.DRAFT, 0),
        "pending_reg_submitted": app_counts.get(constants.SUBMITTED, 0),
        "pending_reg_under_review": app_counts.get(constants.UNDER_REVIEW, 0),
        "pending_reg_ready_for_approval": app_counts.get(constants.READY_FOR_APPROVAL, 0),
        "pending_reg_rejected": app_counts.get(constants.REJECTED, 0),
        # Activity
        "recent_events": events,
    }
    return render(request, "dashboard.html", context)


def _page_window(page_obj, radius=2, edges=2):
    """
    Build a compact pagination window like:
    1 2 & 8 9 10 11 12 & 29 30
    Returns a list of ints and '&' strings.
    """
    total = page_obj.paginator.num_pages
    current = page_obj.number
    pages = set()

    # edges
    for p in range(1, min(edges, total) + 1):
        pages.add(p)
    for p in range(max(1, total - edges + 1), total + 1):
        pages.add(p)

    # window around current
    for p in range(current - radius, current + radius + 1):
        if 1 <= p <= total:
            pages.add(p)

    pages = sorted(pages)
    window = []
    prev = 0
    for p in pages:
        if prev and p != prev + 1:
            window.append("&")
        window.append(p)
        prev = p
    return window


@login_required
@require_app_access
def system_user_list(request):
    """
    List all system users with search, filtering, and sorting capabilities.

    Only accessible by system-level users (Admins, System Admins, System Staff).
    School-level users (School Admins, School Staff, Teachers) cannot access this view.

    Query parameters:
        q: Search by name
        email: Filter by email
        organization: Filter by organization
        sort: Sort field (name, email, organization)
        dir: Sort direction (asc/desc)
        per_page: Number of results per page
        page: Current page number
    """
    # Check if user can access MOE Staff UI
    if not can_access_system_users(request.user):
        return render(request, "accounts/forbidden.html", status=403)

    q = (request.GET.get("q") or "").strip()

    # Filters
    email_filter = (request.GET.get("email") or "").strip()
    organization_filter = (request.GET.get("organization") or "").strip()
    status_filter = (request.GET.get("status") or "active").strip().lower()
    if status_filter not in ("active", "inactive", "all"):
        status_filter = "active"

    # Sorting
    sort = (request.GET.get("sort") or "").strip().lower()
    dir_ = (request.GET.get("dir") or "asc").strip().lower()
    dir_ = "desc" if dir_ == "desc" else "asc"  # sanitize

    # Per-page
    try:
        per_page = int(request.GET.get("per_page", 25))
    except ValueError:
        per_page = 25
    if per_page not in PAGE_SIZE_OPTIONS:
        per_page = 25

    # Base queryset
    system_users_qs = SystemUser.objects.select_related("user")

    # Search by name
    if q:
        system_users_qs = system_users_qs.filter(
            Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
        )

    # Search by email
    if email_filter:
        system_users_qs = system_users_qs.filter(user__email__icontains=email_filter)

    # Filter by organization
    if organization_filter:
        system_users_qs = system_users_qs.filter(organization__icontains=organization_filter)

    # Filter by account status (active accounts by default)
    if status_filter != "all":
        system_users_qs = system_users_qs.filter(user__is_active=(status_filter == "active"))

    # Sorting map
    sort_map = {
        "name": ("user__last_name", "user__first_name"),
        "email": ("user__email", "user__last_name", "user__first_name"),
        "organization": ("organization", "user__last_name", "user__first_name"),
        "position": ("position_title", "user__last_name", "user__first_name"),
    }

    if sort in sort_map:
        order_fields = sort_map[sort]
        if dir_ == "desc":
            order_fields = tuple(f"-{f}" for f in order_fields)
        system_users_qs = system_users_qs.order_by(*order_fields)
    else:
        # Default ordering by name
        system_users_qs = system_users_qs.order_by("user__last_name", "user__first_name")

    # Pagination
    paginator = Paginator(system_users_qs, per_page)
    page_number = request.GET.get("page") or 1
    page_obj = paginator.get_page(page_number)

    # Check if user can edit any system user (for showing Edit buttons)
    # This is a simple check - user must be superuser, Admins, or System Admins
    user_can_edit = (
        request.user.is_superuser
        or request.user.groups.filter(name__in=["Admins", "System Admins"]).exists()
    )

    return render(
        request,
        "core/system_user_list.html",
        {
            "active": "system_users",
            "page_obj": page_obj,
            "q": q,
            "per_page": per_page,
            "page_size_options": PAGE_SIZE_OPTIONS,
            "page_links": _page_window(page_obj),
            # filters
            "email": email_filter,
            "organization": organization_filter,
            "status": status_filter,
            # sorting
            "sort": sort,
            "dir": dir_,
            # permissions
            "user_can_edit": user_can_edit,
        },
    )


@login_required
@require_app_access
def system_user_detail(request, pk):
    """
    Display detailed information for a single system user.

    Only accessible by system-level users (Admins, System Admins, System Staff).
    School-level users (School Admins, School Staff, Teachers) cannot access this view.

    Shows:
    - User account details
    - Organization and position
    - Groups and permissions
    - Audit information
    """
    # Check if user can access MOE Staff UI
    if not can_access_system_users(request.user):
        return render(request, "accounts/forbidden.html", status=403)

    system_user = get_object_or_404(
        SystemUser.objects.select_related("user", "created_by", "last_updated_by").prefetch_related(
            "user__groups__permissions",
            "user__user_permissions",
        ),
        pk=pk,
    )

    user_obj = system_user.user

    groups = (
        user_obj.groups.all()
        .prefetch_related("permissions__content_type")
        .order_by("name")
    )

    group_permissions = []
    for g in groups:
        group_permissions.append(
            {
                "group": g,
                "sections": _summarize_permissions(g.permissions.all()),
            }
        )

    direct_permission_sections = _summarize_permissions(
        user_obj.user_permissions.all().select_related("content_type")
    )

    context = {
        "system_user": system_user,
        "active": "system_users",
        "group_permissions": group_permissions,
        "direct_permission_sections": direct_permission_sections,
        "can_edit": can_edit_system_user(request.user, system_user),
        "can_deactivate": can_deactivate_system_user(request.user, system_user),
    }
    return render(request, "core/system_user_detail.html", context)


@login_required
@require_app_access
def system_user_set_active(request, pk, active):
    """
    Deactivate or reactivate a system user's account (confirm page + POST).

    Deactivation flips ``User.is_active`` only. The SystemUser profile, group
    memberships and every audit reference are kept, so history keeps
    rendering the person's name; they simply can no longer sign in and are
    dropped from admin notifications and the signatory list. Reactivation
    reverses it. Permissions: see can_deactivate_system_user.
    """
    if not can_access_system_users(request.user):
        return render(request, "accounts/forbidden.html", status=403)

    system_user = get_object_or_404(SystemUser.objects.select_related("user"), pk=pk)

    if not can_deactivate_system_user(request.user, system_user):
        raise PermissionDenied

    target = system_user.user
    display_name = target.get_full_name() or target.username

    if target.is_active == active:
        state = "active" if active else "inactive"
        messages.info(request, f"{display_name} is already {state}.")
        return redirect("core:system_user_detail", pk=system_user.pk)

    if request.method == "POST":
        target.is_active = active
        target.save(update_fields=["is_active"])
        system_user.last_updated_by = request.user
        system_user.save(update_fields=["last_updated_by", "last_updated_at"])
        if active:
            messages.success(request, f"{display_name} has been reactivated and can sign in again.")
        else:
            messages.success(
                request,
                f"{display_name} has been deactivated. Their profile, groups and history are kept.",
            )
        return redirect("core:system_user_detail", pk=system_user.pk)

    return render(
        request,
        "core/system_user_set_active.html",
        {
            "active": "system_users",
            "system_user": system_user,
            "activate": active,
        },
    )


@login_required
@require_app_access
def system_user_edit(request, pk):
    """
    Edit a system user's organization, position, and group memberships.

    Permissions:
    - Django Super Users: full access (all fields including groups)
    - Admins group: full access (all fields including groups)
    - System Admins group: can edit organization/position, and can edit groups
      but cannot assign the Admins group.
    - System Staff group: read-only, no edit access
    """
    # Check system-level access first
    if not can_access_system_users(request.user):
        raise PermissionDenied

    system_user = get_object_or_404(
        SystemUser.objects.select_related("user", "created_by", "last_updated_by"),
        pk=pk,
    )

    # Check edit permission
    if not can_edit_system_user(request.user, system_user):
        messages.error(request, "You do not have permission to edit this system user.")
        return redirect("core:system_user_detail", pk=pk)

    # Determine if user can edit groups
    can_edit_groups = can_edit_system_user_groups(request.user, system_user)

    if request.method == "POST":
        form = SystemUserEditForm(
            request.POST,
            request.FILES,
            user=request.user,
            system_user=system_user,
        )
        if form.is_valid():
            # Update SystemUser fields
            system_user.organization = form.cleaned_data["organization"]
            system_user.position_title = form.cleaned_data["position_title"]
            # signature: ClearableFileInput returns False when "clear" was ticked,
            # an UploadedFile when a new file was chosen, or None when untouched.
            sig = form.cleaned_data.get("signature")
            if sig is False:
                system_user.signature.delete(save=False)
            elif sig:
                system_user.signature = sig
            system_user.last_updated_by = request.user
            system_user.save()

            # Update groups only if user has permission
            if can_edit_groups:
                new_groups = form.cleaned_data["groups"]
                # Only update system-level groups, preserve any other groups
                system_groups = [
                    "Admins", "System Admins", "System Staff", "Registration Signatories",
                ]
                # Remove old system-level groups
                system_user.user.groups.remove(
                    *system_user.user.groups.filter(name__in=system_groups)
                )
                # Add new groups
                system_user.user.groups.add(*new_groups)

            messages.success(
                request,
                f"System user {system_user.user.get_full_name() or system_user.user.username} updated successfully.",
            )
            return redirect("core:system_user_detail", pk=pk)
    else:
        form = SystemUserEditForm(
            user=request.user,
            system_user=system_user,
        )

    context = {
        "system_user": system_user,
        "form": form,
        "can_edit_groups": can_edit_groups,
        "active": "system_users",
    }
    return render(request, "core/system_user_edit.html", context)


# ============================================================================
# Self-service profile
# ============================================================================


@login_required
def my_profile(request):
    """
    Let the signed-in user view and edit their *own* profile.

    Access: any authenticated user with a SchoolStaff or SystemUser profile.
    No group is required, so this view deliberately does not use
    @require_app_access: a Registration Signatory with no other role, or an
    approved teacher without a group, can still reach it. The subject is always
    request.user (no pk in the URL), so there is nothing to scope.

    Editable: first/last name; organization and position title for system
    users; signature for Registration Signatories. Groups, email, username and
    account flags are never editable here.
    """
    profile = get_own_profile(request.user)
    if profile is None:
        if request.user.is_superuser or request.user.is_staff:
            return redirect("admin:auth_user_change", request.user.pk)
        return redirect("accounts:no_permissions")

    is_system_user = isinstance(profile, SystemUser)
    can_edit_signature = can_edit_own_signature(request.user)

    if request.method == "POST":
        form = MyProfileForm(
            request.POST,
            request.FILES,
            user=request.user,
            profile=profile,
            can_edit_signature=can_edit_signature,
        )
        if form.is_valid():
            form.save()
            messages.success(request, "Your profile has been updated.")
            return redirect("core:my_profile")
    else:
        form = MyProfileForm(
            user=request.user,
            profile=profile,
            can_edit_signature=can_edit_signature,
        )

    # Link to the full administrative record for users allowed to see it.
    full_profile_url = None
    if is_system_user:
        if can_access_system_users(request.user):
            full_profile_url = reverse("core:system_user_detail", kwargs={"pk": profile.pk})
    elif can_view_staff(request.user, profile):
        full_profile_url = reverse("core:staff_detail", kwargs={"pk": profile.pk})

    context = {
        "form": form,
        "profile": profile,
        "is_system_user": is_system_user,
        "can_edit_signature": can_edit_signature,
        "current_signature": profile.signature if is_system_user else None,
        "group_names": list(request.user.groups.order_by("name").values_list("name", flat=True)),
        "full_profile_url": full_profile_url,
        "active": "my_profile",
    }
    return render(request, "core/my_profile.html", context)


# Note: SPECIAL_PERMISSIONS dictionary removed - no longer needed
# Access control is now based on profile (SchoolStaff/SystemUser) + group membership


@login_required
@require_app_access
def staff_list(request):
    q = (request.GET.get("q") or "").strip()

    # Filters
    school_filter = (
        request.GET.get("school") or ""
    ).strip()  # EmisSchool.emis_school_no
    email_filter = (request.GET.get("email") or "").strip()

    # Sorting
    sort = (request.GET.get("sort") or "").strip().lower()
    dir_ = (request.GET.get("dir") or "asc").strip().lower()
    dir_ = "desc" if dir_ == "desc" else "asc"  # sanitize

    # Per-page
    try:
        per_page = int(request.GET.get("per_page", 25))
    except ValueError:
        per_page = 25
    if per_page not in PAGE_SIZE_OPTIONS:
        per_page = 25

    # Picklists (active only; adjust if you want all)
    schools = EmisSchool.objects.filter(active=True).order_by("emis_school_name")

    # ---- Latest assignment subqueries (for "current appointment" + filtering/sorting helper)
    assignment_qs = SchoolStaffAssignment.objects.filter(school_staff=OuterRef("pk")).order_by(
        "-id"
    )  # most recently created assignment; simple + robust

    latest_school_no = Subquery(assignment_qs.values("school__emis_school_no")[:1])
    latest_school_name = Subquery(assignment_qs.values("school__emis_school_name")[:1])

    staff_qs = (
        SchoolStaff.objects.select_related("user")
        .annotate(
            latest_school_no=latest_school_no,
            latest_school_name=latest_school_name,
        )
        .prefetch_related(
            Prefetch(
                "assignments",
                queryset=SchoolStaffAssignment.objects.select_related(
                    "school", "job_title"
                ),
            ),
            "user__groups",
        )
    )

    # Search by name
    if q:
        staff_qs = staff_qs.filter(
            Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q)
        )

    # Search by email
    if email_filter:
        staff_qs = staff_qs.filter(user__email__icontains=email_filter)

    # Filter by school (any assignment at that school)
    if school_filter:
        staff_qs = staff_qs.filter(
            assignments__school__emis_school_no=school_filter
        ).distinct()

    # Apply row-level permissions
    staff_qs = filter_staff_for_user(staff_qs, request.user)

    # Sorting map: align with table columns: Name, Email, Current Appointment
    sort_map = {
        "name": ("user__last_name", "user__first_name"),
        "email": ("user__email", "user__last_name", "user__first_name"),
        "appointment": (
            "latest_school_name",
            "latest_school_no",
            "user__last_name",
            "user__first_name",
        ),
    }

    if sort in sort_map:
        order_fields = sort_map[sort]
        if dir_ == "desc":
            order_fields = tuple(f"-{f}" for f in order_fields)
        staff_qs = staff_qs.order_by(*order_fields)
    else:
        # Default ordering by name
        staff_qs = staff_qs.order_by("user__last_name", "user__first_name")

    # Pagination
    paginator = Paginator(staff_qs, per_page)
    page_number = request.GET.get("page") or 1
    page_obj = paginator.get_page(page_number)

    # Check if user can edit staff (for showing Edit buttons)
    # Superusers, Admins, System Admins, and School Admins can edit
    user_can_edit = (
        request.user.is_superuser
        or is_admins_group(request.user)
        or _in_group(request.user, GROUP_SYSTEM_ADMINS)
        or is_school_admin(request.user)
    )

    # Check if user can delete staff (for showing Delete buttons)
    # Only Admins and System Admins can delete
    user_can_delete = can_manage_pending_users(request.user)

    return render(
        request,
        "core/staff_list.html",
        {
            "active": "school_staff",
            "page_obj": page_obj,
            "q": q,
            "per_page": per_page,
            "page_size_options": PAGE_SIZE_OPTIONS,
            "page_links": _page_window(page_obj),
            # filters + lists
            "school": school_filter,
            "email": email_filter,
            "schools": schools,
            # sorting
            "sort": sort,
            "dir": dir_,
            # permissions
            "user_can_edit": user_can_edit,
            "user_can_delete": user_can_delete,
        },
    )


@login_required
@require_app_access
def staff_detail(request, pk):
    staff = get_object_or_404(
        SchoolStaff.objects.select_related("user").prefetch_related(
            "assignments__school",
            "assignments__job_title",
            "assignments__created_by",
            "assignments__last_updated_by",
            "user__groups__permissions",
            "user__user_permissions",
        ),
        pk=pk,
    )

    # Permission: can this user view this staff member?
    if not can_view_staff(request.user, staff):
        messages.error(request, "You do not have permission to view this staff member.")
        return redirect("core:staff_list")

    # Permission: who can add memberships?
    can_add_membership = can_create_staff_membership(request.user)

    membership_form = (
        SchoolStaffAssignmentForm(request.POST or None, user=request.user)
        if can_add_membership
        else None
    )

    if request.method == "POST":
        if not can_create_staff_membership(request.user):
            messages.error(
                request, "You do not have permission to add school memberships."
            )
        elif membership_form.is_valid():
            obj = membership_form.save(commit=False)
            obj.school_staff = staff

            # Additional validation: School Admins can only create memberships for their schools
            if not can_create_staff_membership(request.user, obj.school):
                messages.error(
                    request,
                    f"You do not have permission to create memberships for {obj.school.emis_school_name}.",
                )
            else:
                # audit fields (if defined on the model)
                if hasattr(obj, "created_by_id") and obj.created_by_id is None:
                    obj.created_by = request.user
                if hasattr(obj, "last_updated_by_id") and obj.last_updated_by_id is None:
                    obj.last_updated_by = request.user

                obj.save()
                messages.success(request, "School assignment added.")
                return redirect("core:staff_detail", pk=staff.pk)

    user_obj = staff.user

    groups = (
        user_obj.groups.all()
        .prefetch_related("permissions__content_type")
        .order_by("name")
    )

    group_permissions = []
    for g in groups:
        group_permissions.append(
            {
                "group": g,
                "sections": _summarize_permissions(g.permissions.all()),
            }
        )

    direct_permission_sections = _summarize_permissions(
        user_obj.user_permissions.all().select_related("content_type")
    )

    # Build per-assignment edit/delete permissions for template
    assignment_permissions = {}
    for assignment in staff.assignments.all():
        assignment_permissions[assignment.pk] = {
            "can_edit": can_edit_staff_membership(request.user, assignment),
            "can_delete": can_delete_staff_membership(request.user, assignment),
        }

    context = {
        "staff": staff,
        "active": "school_staff",
        "membership_form": membership_form,
        "can_add_membership": can_add_membership,
        "assignment_permissions": assignment_permissions,
        "group_permissions": group_permissions,
        "direct_permission_sections": direct_permission_sections,
        "can_edit": can_edit_staff(request.user, staff),
        "can_delete": can_manage_pending_users(request.user) and staff.user != request.user,
    }
    return render(request, "core/staff_detail.html", context)


@login_required
@require_app_access
def staff_edit(request, pk):
    """
    Edit a school staff member's staff_type and group memberships.

    Permissions:
    - Django Super Users: full access (all fields including groups)
    - Admins group: full access (all fields including groups)
    - System Admins group: can edit all fields including groups,
      but cannot assign the Admins group.
    - School Admins group: can edit staff_type and groups for staff at their schools,
      but cannot assign the Admins group.
    """
    staff = get_object_or_404(
        SchoolStaff.objects.select_related("user", "created_by", "last_updated_by"),
        pk=pk,
    )

    # Check edit permission
    if not can_edit_staff(request.user, staff):
        messages.error(request, "You do not have permission to edit this staff member.")
        return redirect("core:staff_detail", pk=pk)

    # Determine if user can edit groups
    can_edit_groups = can_edit_staff_groups(request.user, staff)

    if request.method == "POST":
        form = SchoolStaffEditForm(
            request.POST,
            user=request.user,
            school_staff=staff,
        )
        if form.is_valid():
            # Update SchoolStaff fields
            staff.staff_type = form.cleaned_data["staff_type"]
            staff.last_updated_by = request.user
            staff.save()

            # Update groups only if user has permission
            if can_edit_groups:
                new_groups = form.cleaned_data["groups"]
                # Only update school-level groups, preserve any other groups
                school_groups = ["Admins", "School Admins", "School Staff", "Teachers"]
                # Remove old school-level groups
                staff.user.groups.remove(
                    *staff.user.groups.filter(name__in=school_groups)
                )
                # Add new groups
                staff.user.groups.add(*new_groups)

            messages.success(
                request,
                f"Staff member {staff.user.get_full_name() or staff.user.username} updated successfully.",
            )
            return redirect("core:staff_detail", pk=pk)
    else:
        form = SchoolStaffEditForm(
            user=request.user,
            school_staff=staff,
        )

    context = {
        "staff": staff,
        "form": form,
        "can_edit_groups": can_edit_groups,
        "active": "school_staff",
    }
    return render(request, "core/staff_edit.html", context)


@login_required
@require_app_access
def staff_membership_edit(request, staff_id, pk):
    """
    Edit an existing SchoolStaffAssignment for a given staff member.
    """
    staff = get_object_or_404(SchoolStaff, pk=staff_id)
    membership = get_object_or_404(
        SchoolStaffAssignment,
        pk=pk,
        school_staff=staff,
    )

    # Permission: check if user can edit this specific membership
    if not can_edit_staff_membership(request.user, membership):
        messages.error(
            request, "You do not have permission to edit this school membership."
        )
        return redirect("core:staff_detail", pk=staff.pk)

    if request.method == "POST":
        form = SchoolStaffAssignmentForm(
            request.POST, instance=membership, user=request.user
        )
        if form.is_valid():
            obj = form.save(commit=False)

            # Additional validation: ensure school hasn't changed to one outside user's scope
            if not can_create_staff_membership(request.user, obj.school):
                messages.error(
                    request,
                    f"You do not have permission to assign memberships for {obj.school.emis_school_name}.",
                )
            else:
                # Audit: stamp last_updated_by if field exists
                if hasattr(obj, "last_updated_by_id"):
                    obj.last_updated_by = request.user

                obj.save()
                messages.success(request, "School assignment updated.")
                return redirect("core:staff_detail", pk=staff.pk)
    else:
        form = SchoolStaffAssignmentForm(instance=membership, user=request.user)

    context = {
        "active": "school_staff",
        "staff": staff,
        "membership": membership,
        "form": form,
    }
    return render(request, "core/staff_membership_edit.html", context)


@login_required
@require_app_access
def staff_membership_delete(request, staff_id, pk):
    """
    Confirm and delete a SchoolStaffAssignment for a given staff member.
    """
    staff = get_object_or_404(SchoolStaff, pk=staff_id)
    membership = get_object_or_404(
        SchoolStaffAssignment,
        pk=pk,
        school_staff=staff,
    )

    # Permission: check if user can delete this specific membership
    if not can_delete_staff_membership(request.user, membership):
        messages.error(
            request, "You do not have permission to delete this school membership."
        )
        return redirect("core:staff_detail", pk=staff.pk)

    if request.method == "POST":
        membership.delete()
        messages.success(request, "School assignment deleted.")
        return redirect("core:staff_detail", pk=staff.pk)

    context = {
        "active": "school_staff",
        "staff": staff,
        "membership": membership,
    }
    return render(request, "core/staff_membership_confirm_delete.html", context)


# ============================================================================
# Pending Users (User Role Assignment)
# ============================================================================


@login_required
@require_app_access
def pending_users_list(request):
    """
    List users who have signed in (via Google OAuth) but don't yet have
    a SchoolStaff or SystemUser profile assigned.

    Excludes users who have an active teacher registration (draft/submitted/under_review),
    as those are tracked in Pending Registrations instead.

    Accessible to users in the Admins or System Admins groups.
    """
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    q = (request.GET.get("q") or "").strip()

    # Sorting
    sort = (request.GET.get("sort") or "").strip().lower()
    dir_ = (request.GET.get("dir") or "asc").strip().lower()
    dir_ = "desc" if dir_ == "desc" else "asc"

    # Per-page
    try:
        per_page = int(request.GET.get("per_page", 25))
    except ValueError:
        per_page = 25
    if per_page not in PAGE_SIZE_OPTIONS:
        per_page = 25

    # Users whose application is tracked in Pending Registrations are excluded
    # here. PENDING_LIST_STATUSES is the exact set that screen shows, so an
    # applicant can never appear on both lists (issue #118).
    from teacher_registration import constants as reg_constants
    from teacher_registration.models import TeacherRegistration

    users_with_active_registration = TeacherRegistration.objects.filter(
        status__in=reg_constants.PENDING_LIST_STATUSES
    ).values_list("user_id", flat=True)

    # Users without either profile (exclude superusers - they have full access already).
    # registration_count flags accounts that still carry registration history
    # (e.g. an approved registration whose teacher profile was later deleted);
    # the template hides the delete action for those and the delete view
    # refuses them regardless.
    pending_users_qs = (
        User.objects.filter(
            school_staff__isnull=True,
            system_user__isnull=True,
            is_superuser=False,
        )
        .exclude(id__in=users_with_active_registration)
        .annotate(registration_count=Count("teacher_registrations"))
    )

    # Search by name or email
    if q:
        pending_users_qs = pending_users_qs.filter(
            Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
            | Q(username__icontains=q)
        )

    # Sorting map
    sort_map = {
        "name": ("last_name", "first_name"),
        "email": ("email", "last_name", "first_name"),
        "username": ("username",),
        "joined": ("date_joined",),
    }

    if sort in sort_map:
        order_fields = sort_map[sort]
        if dir_ == "desc":
            order_fields = tuple(f"-{f}" for f in order_fields)
        pending_users_qs = pending_users_qs.order_by(*order_fields)
    else:
        # Default: newest sign-ins first
        pending_users_qs = pending_users_qs.order_by("-date_joined")

    # Pagination
    paginator = Paginator(pending_users_qs, per_page)
    page_number = request.GET.get("page") or 1
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "core/pending_users_list.html",
        {
            "active": "pending_users",
            "page_obj": page_obj,
            "q": q,
            "sort": sort,
            "dir": dir_,
            "per_page": per_page,
            "page_size_options": PAGE_SIZE_OPTIONS,
            "page_links": _page_window(page_obj),
        },
    )


@login_required
@require_app_access
def assign_school_staff(request, user_id):
    """
    Assign a pending user as School Staff.

    Creates a SchoolStaff profile and assigns them to selected groups.
    Accessible to users in the Admins or System Admins groups.
    """
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    target_user = get_object_or_404(User, pk=user_id)

    # Check if user already has a SchoolStaff profile
    if hasattr(target_user, "school_staff"):
        messages.warning(request, f"{target_user} already has a School Staff profile.")
        return redirect("core:pending_users_list")

    if request.method == "POST":
        form = AssignSchoolStaffForm(request.POST, user=request.user)
        if form.is_valid():
            # Create SchoolStaff profile
            staff = SchoolStaff.objects.create(
                user=target_user,
                staff_type=form.cleaned_data["staff_type"],
                created_by=request.user,
                last_updated_by=request.user,
            )

            # Assign groups
            groups = form.cleaned_data["groups"]
            target_user.groups.add(*groups)

            messages.success(
                request,
                f"{target_user.get_full_name() or target_user.username} has been assigned as School Staff.",
            )
            return redirect("core:staff_detail", pk=staff.pk)
    else:
        form = AssignSchoolStaffForm(user=request.user)

    return render(
        request,
        "core/assign_school_staff.html",
        {
            "active": "pending_users",
            "target_user": target_user,
            "form": form,
        },
    )


@login_required
@require_app_access
def assign_system_user(request, user_id):
    """
    Assign a pending user as a System User.

    Creates a SystemUser profile and assigns them to selected groups.
    Accessible to users in the Admins or System Admins groups.
    """
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    target_user = get_object_or_404(User, pk=user_id)

    # Check if user already has a SystemUser profile
    if hasattr(target_user, "system_user"):
        messages.warning(request, f"{target_user} already has a System User profile.")
        return redirect("core:pending_users_list")

    if request.method == "POST":
        form = AssignSystemUserForm(request.POST, user=request.user)
        if form.is_valid():
            # Create SystemUser profile
            system_user = SystemUser.objects.create(
                user=target_user,
                organization=form.cleaned_data.get("organization", ""),
                position_title=form.cleaned_data.get("position_title", ""),
                created_by=request.user,
                last_updated_by=request.user,
            )

            # Assign groups
            groups = form.cleaned_data["groups"]
            target_user.groups.add(*groups)

            messages.success(
                request,
                f"{target_user.get_full_name() or target_user.username} has been assigned as a System User.",
            )
            return redirect("core:system_user_detail", pk=system_user.pk)
    else:
        form = AssignSystemUserForm(user=request.user)

    return render(
        request,
        "core/assign_system_user.html",
        {
            "active": "pending_users",
            "target_user": target_user,
            "form": form,
        },
    )


def pending_user_delete_blockers(target_user, acting_user):
    """
    Every reason ``target_user`` must NOT be deleted from Pending Users.

    An empty list means the account is a genuine stray sign-in: no profile,
    no system role, and no registration record in any status. All checks run
    so the confirmation page can show the full picture.
    """
    from teacher_registration.models import TeacherRegistration

    blockers = []
    if hasattr(target_user, "school_staff"):
        blockers.append("has a School Staff profile")
    if hasattr(target_user, "system_user"):
        blockers.append("has a System User profile")
    if target_user.is_superuser:
        blockers.append("is a superuser")
    elif is_system_account(target_user):
        blockers.append("is an MOE staff account (admin flag or system-wide group)")
    if target_user == acting_user:
        blockers.append("is your own account")
    registration_count = TeacherRegistration.objects.filter(user=target_user).count()
    if registration_count:
        plural = "s" if registration_count != 1 else ""
        blockers.append(
            f"has {registration_count} teacher registration record{plural} "
            "(any status counts; remove them via Pending Registrations first "
            "if that is really intended)"
        )
    return blockers


@login_required
@require_app_access
def delete_pending_user(request, user_id):
    """
    Delete a pending user: an account that signed in but was never assigned a
    role and never touched the registration workflow.

    Accessible to users in the Admins or System Admins groups.

    Defence in depth (issue #118):
    - Refused when the account has a SchoolStaff or SystemUser profile, is a
      superuser or MOE staff account, is the acting user, or has a
      TeacherRegistration in ANY status (see pending_user_delete_blockers).
    - The POST must repeat the account's email as a typed confirmation.
    - TeacherRegistration.user is PROTECT, so even if a check is bypassed the
      database refuses to cascade registration data away.
    """
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    target_user = get_object_or_404(User, pk=user_id)
    blockers = pending_user_delete_blockers(target_user, request.user)
    expected_confirmation = (target_user.email or target_user.username).strip().lower()

    if request.method == "POST":
        if blockers:
            messages.error(
                request,
                f"{target_user} cannot be deleted: " + "; ".join(blockers) + ".",
            )
            return redirect("core:pending_users_list")

        typed = (request.POST.get("confirm_identifier") or "").strip().lower()
        if typed != expected_confirmation:
            messages.error(
                request,
                "The confirmation text did not match the account's email. Nothing was deleted.",
            )
            return redirect("core:delete_pending_user", user_id=target_user.pk)

        username = target_user.username
        full_name = target_user.get_full_name() or username
        try:
            with transaction.atomic():
                target_user.delete()
        except ProtectedError:
            messages.error(
                request,
                f"'{full_name}' is still referenced by registration records and was not deleted.",
            )
            return redirect("core:pending_users_list")

        logger.warning(
            "Pending user %s (id=%s) deleted by %s (id=%s)",
            username,
            user_id,
            request.user.username,
            request.user.pk,
        )
        messages.success(request, f"User '{full_name}' has been deleted.")
        return redirect("core:pending_users_list")

    return render(
        request,
        "core/delete_pending_user.html",
        {
            "active": "pending_users",
            "target_user": target_user,
            "blockers": blockers,
            "expected_confirmation": expected_confirmation,
        },
    )


def _safe_next_url(request, fallback):
    """A same-host ``next`` from the query string or the posted form, else ``fallback``."""
    from django.utils.http import url_has_allowed_host_and_scheme

    candidate = request.POST.get("next") or request.GET.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return fallback


@login_required
@require_app_access
def change_login_email(request, user_id):
    """
    Change the sign-in email of any user account (issue #122).

    Admins group only (System Admins are refused). Works for teachers, MOE
    staff, applicants with a pending registration and pending users alike,
    because the email lives on the account, not on the role. The application
    and its documents are never touched; see core/login_email.py for what is
    changed and what is refused.
    """
    if not is_admins_group(request.user):
        raise PermissionDenied

    target_user = get_object_or_404(User, pk=user_id)
    blockers = login_email_change_blockers(target_user, request.user)
    next_url = _safe_next_url(request, reverse("core:pending_users_list"))

    if request.method == "POST":
        if blockers:
            messages.error(
                request,
                f"The sign-in email of {target_user} cannot be changed here: " + "; ".join(blockers) + ".",
            )
            return redirect(next_url)
        form = ChangeLoginEmailForm(request.POST, target_user=target_user)
        if form.is_valid():
            result = apply_login_email_change(target_user, form.cleaned_data["new_email"], request.user)
            send_login_email_changed(
                user=target_user,
                old_email=result["old_email"],
                new_email=result["new_email"],
                changed_by=request.user,
                login_url=request.build_absolute_uri(reverse("accounts:login")),
            )
            messages.success(
                request,
                f"Sign-in email changed from {result['old_email'] or 'none'} to {result['new_email']}. "
                "The person can now sign in with the new address; their previous Google link was removed "
                "and any open sessions were ended.",
            )
            return redirect(next_url)
    else:
        form = ChangeLoginEmailForm(target_user=target_user)

    from allauth.socialaccount.models import SocialAccount
    from teacher_registration.models import TeacherRegistration

    return render(
        request,
        "core/change_login_email.html",
        {
            "active": "pending_users",
            "target_user": target_user,
            "blockers": blockers,
            "form": form,
            "next_url": next_url,
            "social_providers": sorted(
                set(SocialAccount.objects.filter(user=target_user).values_list("provider", flat=True))
            ),
            "registration_count": TeacherRegistration.objects.filter(user=target_user).count(),
            "has_school_staff": hasattr(target_user, "school_staff"),
            "has_system_user": hasattr(target_user, "system_user"),
        },
    )


@login_required
@require_app_access
def staff_delete(request, pk):
    """
    Delete a School Staff record.

    Deletes the SchoolStaff profile (and related assignments/documents),
    leaving the Django User intact as a pending user.

    Accessible to users in the Admins or System Admins groups.
    """
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    staff = get_object_or_404(SchoolStaff.objects.select_related("user"), pk=pk)

    # Prevent deleting yourself
    if staff.user == request.user:
        messages.error(request, "You cannot delete your own staff profile.")
        return redirect("core:staff_detail", pk=pk)

    if request.method == "POST":
        user = staff.user
        full_name = user.get_full_name() or user.username
        staff.delete()
        messages.success(
            request,
            f"Staff profile for '{full_name}' has been deleted. "
            f"The user account remains as a pending user.",
        )
        return redirect("core:staff_list")

    return render(
        request,
        "core/staff_delete.html",
        {
            "active": "school_staff",
            "staff": staff,
        },
    )


# ============================================================================
# Utilities: PDF Split & Merge
# ============================================================================

PDF_SPLIT_TMP_DIR = Path(settings.MEDIA_ROOT) / "tmp" / "pdf_split"
MAX_PDF_UPLOAD_SIZE = 50 * 1024 * 1024  # 50 MB


def _cleanup_old_split_jobs(max_age_hours=24):
    """Remove split job directories older than max_age_hours."""
    if not PDF_SPLIT_TMP_DIR.exists():
        return
    cutoff = timezone.now().timestamp() - (max_age_hours * 3600)
    for job_dir in PDF_SPLIT_TMP_DIR.iterdir():
        if job_dir.is_dir() and job_dir.stat().st_mtime < cutoff:
            shutil.rmtree(job_dir, ignore_errors=True)


def _generate_page_filename(page_num):
    """Generate a simple page-numbered filename."""
    return f"page_{page_num:03d}.pdf"


@login_required
@require_app_access
def pdf_split(request):
    """Upload a PDF and split it into individual pages."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if PdfReader is None:
        messages.error(request, "The pypdf library is not installed. Please install it with: pip install pypdf")
        return render(request, "core/pdf_split.html", {"active": "pdf_split"})

    if request.method == "POST":
        uploaded_file = request.FILES.get("pdf_file")
        if not uploaded_file:
            messages.error(request, "Please select a PDF file to upload.")
            return render(request, "core/pdf_split.html", {"active": "pdf_split"})

        # Validate file type
        if not uploaded_file.name.lower().endswith(".pdf"):
            messages.error(request, "Only PDF files are accepted.")
            return render(request, "core/pdf_split.html", {"active": "pdf_split"})

        # Validate file size
        if uploaded_file.size > MAX_PDF_UPLOAD_SIZE:
            messages.error(request, "File size exceeds the 50 MB limit.")
            return render(request, "core/pdf_split.html", {"active": "pdf_split"})

        # Clean up old jobs before creating a new one
        _cleanup_old_split_jobs()

        try:
            reader = PdfReader(uploaded_file)
            total_pages = len(reader.pages)

            if total_pages < 2:
                messages.warning(
                    request,
                    "This PDF has only one page. There is nothing to split.",
                )
                return render(request, "core/pdf_split.html", {"active": "pdf_split"})

            # Create job directory
            job_id = uuid.uuid4().hex
            job_dir = PDF_SPLIT_TMP_DIR / job_id
            job_dir.mkdir(parents=True, exist_ok=True)

            pages_meta = []
            for i, page in enumerate(reader.pages, start=1):
                filename = _generate_page_filename(i)
                writer = PdfWriter()
                writer.add_page(page)
                filepath = job_dir / filename
                with open(filepath, "wb") as f:
                    writer.write(f)
                pages_meta.append({"page_num": i, "filename": filename})

            # Save metadata
            metadata = {
                "original_filename": uploaded_file.name,
                "total_pages": total_pages,
                "pages": pages_meta,
            }
            with open(job_dir / "metadata.json", "w") as f:
                json.dump(metadata, f)

            return redirect("core:pdf_split_results", job_id=job_id)

        except Exception as e:
            messages.error(request, f"Error processing PDF: {e}")
            return render(request, "core/pdf_split.html", {"active": "pdf_split"})

    return render(request, "core/pdf_split.html", {"active": "pdf_split"})


@login_required
@require_app_access
def pdf_split_results(request, job_id):
    """Display results of a PDF split operation."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    # Validate job_id format (hex UUID)
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise PermissionDenied

    job_dir = PDF_SPLIT_TMP_DIR / job_id
    metadata_path = job_dir / "metadata.json"

    if not metadata_path.exists():
        messages.error(request, "Split results not found or have expired.")
        return redirect("core:pdf_split")

    with open(metadata_path) as f:
        metadata = json.load(f)

    return render(
        request,
        "core/pdf_split.html",
        {
            "active": "pdf_split",
            "results": metadata,
            "job_id": job_id,
        },
    )


@login_required
@require_app_access
def pdf_split_download(request, job_id, page_num):
    """Download a single split page."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise PermissionDenied

    job_dir = PDF_SPLIT_TMP_DIR / job_id
    metadata_path = job_dir / "metadata.json"

    if not metadata_path.exists():
        messages.error(request, "Split results not found or have expired.")
        return redirect("core:pdf_split")

    with open(metadata_path) as f:
        metadata = json.load(f)

    # Find the page
    page_info = None
    for p in metadata["pages"]:
        if p["page_num"] == page_num:
            page_info = p
            break

    if not page_info:
        messages.error(request, "Page not found.")
        return redirect("core:pdf_split_results", job_id=job_id)

    filepath = job_dir / page_info["filename"]
    if not filepath.exists():
        messages.error(request, "File not found.")
        return redirect("core:pdf_split_results", job_id=job_id)

    return FileResponse(
        open(filepath, "rb"),
        as_attachment=True,
        filename=page_info["filename"],
    )


@login_required
@require_app_access
def pdf_split_download_all(request, job_id):
    """Download all split pages as a ZIP file."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise PermissionDenied

    job_dir = PDF_SPLIT_TMP_DIR / job_id
    metadata_path = job_dir / "metadata.json"

    if not metadata_path.exists():
        messages.error(request, "Split results not found or have expired.")
        return redirect("core:pdf_split")

    with open(metadata_path) as f:
        metadata = json.load(f)

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for page_info in metadata["pages"]:
            filepath = job_dir / page_info["filename"]
            if filepath.exists():
                zf.write(filepath, page_info["filename"])

    buffer.seek(0)
    original_stem = Path(metadata["original_filename"]).stem
    zip_filename = f"{original_stem}_split.zip"

    response = HttpResponse(buffer.read(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{zip_filename}"'
    return response


@login_required
@require_app_access
def pdf_merge(request):
    """Upload multiple PDF files and merge them into one."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if PdfWriter is None:
        messages.error(request, "The pypdf library is not installed. Please install it with: pip install pypdf")
        return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})

    if request.method == "POST":
        pdf_files = request.FILES.getlist("pdf_files")

        if len(pdf_files) < 2:
            messages.error(request, "Please select at least two PDF files to merge.")
            return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})

        # Validate all files
        for f in pdf_files:
            if not f.name.lower().endswith(".pdf"):
                messages.error(request, f"'{f.name}' is not a PDF file.")
                return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})
            if f.size > MAX_PDF_UPLOAD_SIZE:
                messages.error(request, f"'{f.name}' exceeds the 50 MB size limit.")
                return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})

        try:
            writer = PdfWriter()
            for f in pdf_files:
                reader = PdfReader(f)
                for page in reader.pages:
                    writer.add_page(page)

            buffer = BytesIO()
            writer.write(buffer)
            buffer.seek(0)

            response = HttpResponse(buffer.read(), content_type="application/pdf")
            response["Content-Disposition"] = 'attachment; filename="merged.pdf"'
            return response

        except Exception as e:
            messages.error(request, f"Error merging PDFs: {e}")
            return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})

    return render(request, "core/pdf_merge.html", {"active": "pdf_merge"})


@login_required
@require_app_access
def test_email(request):
    """Send a test email so admins can confirm the server can deliver mail."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if request.method == "POST":
        form = TestEmailForm(request.POST)
        if form.is_valid():
            recipient = form.cleaned_data["recipient"]
            try:
                send_test_email(recipient=recipient, sent_by=request.user)
            except Exception as e:
                logger.exception("test_email: sending to %s failed", recipient)
                messages.error(
                    request,
                    f"Sending the test email to {recipient} failed: {type(e).__name__}: {e}",
                )
            else:
                messages.success(
                    request,
                    f"Test email sent to {recipient}. Check that mailbox (including spam) to confirm delivery.",
                )
                return redirect("core:test_email")
    else:
        form = TestEmailForm(initial={"recipient": request.user.email})

    email_config = {
        "host": settings.EMAIL_HOST,
        "port": settings.EMAIL_PORT,
        "user": settings.EMAIL_HOST_USER,
        "use_tls": settings.EMAIL_USE_TLS,
        "use_ssl": settings.EMAIL_USE_SSL,
        "from_email": settings.DEFAULT_FROM_EMAIL,
        "backend": settings.EMAIL_BACKEND,
    }

    return render(
        request,
        "core/test_email.html",
        {"active": "test_email", "form": form, "email_config": email_config},
    )


# ============================================================================
# Settings
# ============================================================================


@login_required
@require_app_access
def admin_settings(request):
    """Admin settings page with EMIS lookup sync action and org branding."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    org_settings = OrgSettings.load()

    if request.method == "POST":
        org_form = OrgSettingsForm(request.POST, request.FILES, instance=org_settings)
        if org_form.is_valid():
            org_form.save()
            messages.success(request, "Organization settings updated.")
            return redirect("core:settings")
    else:
        org_form = OrgSettingsForm(instance=org_settings)

    # Build lookup summary with counts
    lookup_categories = []
    for slug, config in LOOKUP_REGISTRY.items():
        lookup_categories.append({
            "slug": slug,
            "label": config["label"],
            "icon": config["icon"],
            "count": config["model"].objects.count(),
        })

    return render(request, "core/settings.html", {
        "active": "settings",
        "lookup_categories": lookup_categories,
        "org_settings": org_settings,
        "org_form": org_form,
    })


@login_required
@require_app_access
def sync_emis_lookups(request):
    """Run the emis_sync_lookups management command via AJAX."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if request.method != "POST":
        return redirect("core:settings")

    try:
        out = StringIO()
        call_command("emis_sync_lookups", stdout=out)
        msg = out.getvalue().strip()
        ok = True
    except Exception as e:
        msg = f"Sync failed: {e}"
        ok = False

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"ok": ok, "message": msg})

    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    return redirect("core:settings")


# Lookup registry: slug → model + display config
LOOKUP_REGISTRY = OrderedDict([
    ("schools", {
        "model": EmisSchool,
        "label": "Schools",
        "icon": "bi-building",
        "fields": [("emis_school_no", "School No."), ("emis_school_name", "Name")],
    }),
    ("class-levels", {
        "model": EmisClassLevel,
        "label": "Class Levels",
        "icon": "bi-list-ol",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("job-titles", {
        "model": EmisJobTitle,
        "label": "Job Titles",
        "icon": "bi-briefcase",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("school-years", {
        "model": EmisWarehouseYear,
        "label": "School Years",
        "icon": "bi-calendar",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("subjects", {
        "model": EmisSubject,
        "label": "Subjects",
        "icon": "bi-book",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("qualifications", {
        "model": EmisTeacherQual,
        "label": "Teacher Qualifications",
        "icon": "bi-mortarboard",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("marital-statuses", {
        "model": EmisMaritalStatus,
        "label": "Marital Statuses",
        "icon": "bi-people",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("islands", {
        "model": EmisIsland,
        "label": "Islands",
        "icon": "bi-geo-alt",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("teacher-statuses", {
        "model": EmisTeacherStatus,
        "label": "Teacher Statuses",
        "icon": "bi-person-badge",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("registration-statuses", {
        "model": EmisTeacherRegistrationStatus,
        "label": "Registration Statuses",
        "icon": "bi-award",
        "fields": [("code", "Code"), ("label", "Label"), ("validity_value", "Validity"), ("validity_unit", "Unit")],
        "extra_editable": ["validity_value", "validity_unit"],
    }),
    ("education-levels", {
        "model": EmisEducationLevel,
        "label": "Education Levels",
        "icon": "bi-bar-chart-steps",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("link-types", {
        "model": EmisTeacherLinkType,
        "label": "Teacher Link Types",
        "icon": "bi-link-45deg",
        "fields": [("code", "Code"), ("label", "Label"), ("needs_renewal", "Needs Renewal")],
    }),
    ("genders", {
        "model": EmisGender,
        "label": "Genders",
        "icon": "bi-gender-ambiguous",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("pd-focuses", {
        "model": EmisTeacherPdFocus,
        "label": "PD Focuses",
        "icon": "bi-bullseye",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("pd-formats", {
        "model": EmisTeacherPdFormat,
        "label": "PD Formats",
        "icon": "bi-collection",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("pd-types", {
        "model": EmisTeacherPdType,
        "label": "PD Types",
        "icon": "bi-tags",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
    ("nationalities", {
        "model": EmisNationality,
        "label": "Nationalities",
        "icon": "bi-flag",
        "fields": [("code", "Code"), ("label", "Label")],
    }),
])


@login_required
@require_app_access
def settings_lookup_list(request, slug):
    """List view for a single EMIS lookup model."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    config = LOOKUP_REGISTRY.get(slug)
    if not config:
        from django.http import Http404
        raise Http404

    model = config["model"]
    items = model.objects.all()

    return render(request, "core/settings_lookup_list.html", {
        "active": "settings",
        "slug": slug,
        "config": config,
        "items": items,
    })


@login_required
@require_app_access
def settings_condition_types(request):
    """
    List, create, and toggle the LookupCondition entries used when attaching
    conditions to a conditional teacher registration.

    Restricted to the Admins group (locally-managed lookup, no EMIS sync).
    """
    if not is_admins_group(request.user):
        raise PermissionDenied

    from teacher_registration.models import LookupCondition

    if request.method == "POST":
        code = (request.POST.get("code") or "").strip()
        label = (request.POST.get("label") or "").strip()

        if not code or not label:
            messages.error(request, "Both code and label are required.")
        elif len(code) > 64:
            messages.error(request, "Code must be 64 characters or fewer.")
        elif len(label) > 128:
            messages.error(request, "Label must be 128 characters or fewer.")
        elif LookupCondition.objects.filter(code=code).exists():
            messages.error(request, f"A condition type with code '{code}' already exists.")
        else:
            LookupCondition.objects.create(code=code, label=label, active=True)
            messages.success(request, f"Condition type '{label}' added.")
        return redirect("core:settings_condition_types")

    items = LookupCondition.objects.all()
    return render(request, "core/settings_condition_types.html", {
        "active": "settings",
        "items": items,
    })


@login_required
@require_app_access
def settings_condition_type_update(request, pk):
    """AJAX endpoint to update label or toggle active on a LookupCondition."""
    if not is_admins_group(request.user):
        raise PermissionDenied

    if request.method != "POST":
        return JsonResponse({"ok": False, "message": "POST required"}, status=405)

    from teacher_registration.models import LookupCondition

    try:
        item = LookupCondition.objects.get(pk=pk)
    except LookupCondition.DoesNotExist:
        return JsonResponse({"ok": False, "message": "Condition type not found"}, status=404)

    update_fields = []

    if "label" in request.POST:
        label = (request.POST["label"] or "").strip()
        if not label:
            return JsonResponse({"ok": False, "message": "Label cannot be empty"}, status=400)
        if len(label) > 128:
            return JsonResponse({"ok": False, "message": "Label too long"}, status=400)
        item.label = label
        update_fields.append("label")

    if "active" in request.POST:
        item.active = request.POST["active"] == "true"
        update_fields.append("active")

    if update_fields:
        item.save(update_fields=update_fields)

    return JsonResponse({"ok": True})


@login_required
@require_app_access
def settings_lookup_update(request, slug, pk):
    """AJAX endpoint to update editable fields on a lookup item."""
    if not can_manage_pending_users(request.user):
        raise PermissionDenied

    if request.method != "POST":
        return JsonResponse({"ok": False, "message": "POST required"}, status=405)

    config = LOOKUP_REGISTRY.get(slug)
    if not config:
        return JsonResponse({"ok": False, "message": "Unknown lookup"}, status=404)

    model = config["model"]
    try:
        item = model.objects.get(pk=pk)
    except model.DoesNotExist:
        return JsonResponse({"ok": False, "message": "Item not found"}, status=404)

    update_fields = []

    # All models support toggling active
    if "active" in request.POST:
        item.active = request.POST["active"] == "true"
        update_fields.append("active")

    # Extra editable fields (e.g. validity_value/validity_unit on registration statuses)
    for field_name in config.get("extra_editable", []):
        if field_name in request.POST:
            value = request.POST[field_name]
            if field_name == "validity_value":
                item.validity_value = int(value) if value else None
            else:
                setattr(item, field_name, value)
            update_fields.append(field_name)

    if update_fields:
        item.save(update_fields=update_fields)

    return JsonResponse({"ok": True})


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@login_required
@require_app_access
def reports_index(request):
    """Landing page listing available reports."""
    reports = [
        {
            "title": "Teacher Registration Summary",
            "description": (
                "Overview of registered teachers by registration status, "
                "application pipeline, geographic distribution, and school assignments."
            ),
            "url": reverse("core:report_teacher_summary"),
            "icon": "bi-mortarboard",
        },
    ]
    return render(request, "core/reports.html", {"active": "reports", "reports": reports})


@login_required
@require_app_access
def report_teacher_summary(request):
    """Generate a Teacher Registration Summary PDF via WeasyPrint."""
    try:
        from weasyprint import HTML as WeasyHTML
    except (ImportError, OSError):
        messages.error(
            request,
            "PDF generation is not available. WeasyPrint requires GTK libraries. "
            "See https://doc.courtbouillon.org/weasyprint/stable/first_steps.html",
        )
        return redirect("core:reports")

    import math

    from core import warehouse
    from teacher_registration import constants

    now = timezone.now()
    summary = warehouse.summary()
    staff_counts = summary["staff"]
    total_staff = staff_counts["total"]
    teaching_staff = staff_counts["teaching"]
    non_teaching_staff = staff_counts["non_teaching"]
    staff_added_recent = staff_counts["added_last_30_days"]
    staff_unassigned = staff_counts["unassigned_to_school"]
    active_schools = summary["active_schools"]
    expiring_next_12_months = sum(e["count"] for e in summary["expiring"])

    # --- Registration status breakdown (bars relative to the largest bucket) ---
    def _reg_status_color(label):
        # Mirror EmisTeacherRegistrationStatus.badge_class substring matching so the
        # real EMIS labels (e.g. "Limited authority to teach") resolve to a color
        # instead of falling back to gray.
        label_lower = (label or "").lower()
        if "full" in label_lower and "condition" in label_lower:
            return "#7b1fa2"  # bg-reg-conditional
        elif "full" in label_lower:
            return "#4a148c"  # bg-reg-full
        elif "provisional" in label_lower:
            return "#ab47bc"  # bg-reg-provisional
        elif "limited" in label_lower:
            return "#ce93d8"  # bg-reg-limited
        elif "expired" in label_lower:
            return "#757575"  # bg-reg-expired
        return "#6c757d"

    reg_status_rows = summary["registration_status"]
    max_reg_count = max((r["count"] for r in reg_status_rows), default=1) or 1
    reg_status_data = [
        {
            "label": r["label"],
            "count": r["count"],
            "pct": round(r["count"] / max_reg_count * 100),
            "color": _reg_status_color(r["label"]),
        }
        for r in reg_status_rows
    ]

    # --- Application pipeline ---
    pipeline_colors = {
        constants.DRAFT: "#78909c",
        constants.SUBMITTED: "#1565c0",
        constants.UNDER_REVIEW: "#f9a825",
        constants.READY_FOR_APPROVAL: "#9e9d24",
        constants.APPROVED: "#43a047",
        constants.REJECTED: "#e53935",
    }
    pipeline_data = [
        {"label": r["label"], "count": r["count"], "color": pipeline_colors[r["code"]]}
        for r in summary["applications"]["by_status"]
        if r["code"] in pipeline_colors
    ]
    total_applications = summary["applications"]["total"]
    max_pipeline = max((p["count"] for p in pipeline_data), default=1) or 1
    for p in pipeline_data:
        p["pct"] = round(p["count"] / max_pipeline * 100)

    # --- Teachers by island, top 10 schools ---
    island_data = summary["home_island"]
    school_data = warehouse.school_staff_counts(limit=10)

    # --- Monthly approvals: the last six calendar months (UTC) ---
    monthly_trend = [
        {"month": r["month_start"].strftime("%b"), "count": r["approved"]}
        for r in warehouse.last_months(warehouse.monthly(), 6, now=now)
    ]
    max_trend = max((m["count"] for m in monthly_trend), default=0) or 1

    # Pre-calculate SVG bar chart geometry
    chart_h = 110  # max bar height in SVG units
    chart_baseline = 120  # y position of baseline
    for idx, m in enumerate(monthly_trend):
        bar_h = round(m["count"] / max_trend * chart_h)
        m["bar_x"] = 35 + idx * 33
        m["bar_y"] = chart_baseline - bar_h
        m["bar_h"] = bar_h
        m["label_x"] = 35 + idx * 33 + 12  # center of 25-wide bar
        m["value_y"] = chart_baseline - bar_h - 3
        m["is_last"] = idx == len(monthly_trend) - 1

    # --- Donut: staff composition, teaching vs non-teaching ---
    donut_segments = []
    if teaching_staff:
        donut_segments.append({"label": "Teaching", "count": teaching_staff, "color": "#1565c0"})
    if non_teaching_staff:
        donut_segments.append({"label": "Non-Teaching", "count": non_teaching_staff, "color": "#7b1fa2"})
    donut_total = sum(s["count"] for s in donut_segments) or 1

    # Pre-calculate SVG arc paths for the donut chart
    cx, cy, r_outer, r_inner = 80, 80, 70, 42
    start_angle = -90  # start at top (12 o'clock)
    for seg in donut_segments:
        fraction = seg["count"] / donut_total
        # A full circle has coincident end points and draws nothing; stop just short.
        sweep = min(fraction * 360, 359.99)
        end_angle = start_angle + sweep

        # Outer arc
        x1_o = cx + r_outer * math.cos(math.radians(start_angle))
        y1_o = cy + r_outer * math.sin(math.radians(start_angle))
        x2_o = cx + r_outer * math.cos(math.radians(end_angle))
        y2_o = cy + r_outer * math.sin(math.radians(end_angle))
        # Inner arc
        x1_i = cx + r_inner * math.cos(math.radians(end_angle))
        y1_i = cy + r_inner * math.sin(math.radians(end_angle))
        x2_i = cx + r_inner * math.cos(math.radians(start_angle))
        y2_i = cy + r_inner * math.sin(math.radians(start_angle))

        large_arc = 1 if sweep > 180 else 0
        seg["arc_path"] = (
            f"M {x1_o:.1f} {y1_o:.1f} "
            f"A {r_outer} {r_outer} 0 {large_arc} 1 {x2_o:.1f} {y2_o:.1f} "
            f"L {x1_i:.1f} {y1_i:.1f} "
            f"A {r_inner} {r_inner} 0 {large_arc} 0 {x2_i:.1f} {y2_i:.1f} Z"
        )
        seg["pct"] = round(fraction * 100)
        start_angle = end_angle

    # --- Logo path (absolute filesystem path for WeasyPrint) ---
    emis_context_str = getattr(settings, "EMIS", {}).get("CONTEXT", "Pacific EMIS")
    logo_name = emis_context_str.split()[0].lower()
    logo_path = Path(settings.BASE_DIR) / "static" / "app" / "logos" / f"{logo_name}.png"
    if not logo_path.exists():
        logo_path = None
    logo_uri = logo_path.as_uri() if logo_path else ""

    # --- CSS path ---
    css_path = Path(settings.BASE_DIR) / "static" / "app" / "reports.css"
    css_uri = css_path.as_uri() if css_path.exists() else ""

    context = {
        "emis_context": emis_context_str,
        "logo_uri": logo_uri,
        "css_uri": css_uri,
        "generated_at": now,
        "generated_by": request.user.get_full_name() or request.user.username,
        # KPIs
        "total_staff": total_staff,
        "teaching_staff": teaching_staff,
        "non_teaching_staff": non_teaching_staff,
        "staff_added_recent": staff_added_recent,
        "staff_unassigned": staff_unassigned,
        "expiring_next_12_months": expiring_next_12_months,
        "active_schools": active_schools,
        "total_applications": total_applications,
        # Breakdowns
        "reg_status_data": reg_status_data,
        "pipeline_data": pipeline_data,
        "island_data": island_data,
        "school_data": school_data,
        # Charts
        "monthly_trend": monthly_trend,
        "max_trend": max_trend,
        "donut_segments": donut_segments,
        "donut_total": donut_total,
    }

    html_string = render_to_string(
        "teacher_registration/reports/teacher_summary_pdf.html", context, request=request
    )
    pdf_bytes = WeasyHTML(string=html_string).write_pdf()

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    filename = f"teacher_registration_summary_{now.strftime('%Y%m%d')}.pdf"
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response
