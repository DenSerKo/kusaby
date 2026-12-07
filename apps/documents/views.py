import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.decorators import api_login_required
from apps.accounts.models import SabyConnection
from apps.documents.filters import EventsFilter
from apps.documents.forms import ApprovalRuleForm
from apps.documents.models import ApprovalItem, ApprovalRule, ApprovalRun
from apps.documents.services import get_events, get_organizations
from apps.documents.tasks import approve_document_task, _refresh_run_status
from clients.exceptions import SabyAPIError, SabyResponseError

logger = logging.getLogger(__name__)


def _error_context(exc):
    if isinstance(exc, SabyAPIError):
        return exc.message, exc.details, exc.http_status or 502
    if isinstance(exc, httpx.HTTPStatusError):
        body = exc.response.text.strip()
        message = f"СБИС вернул HTTP {exc.response.status_code}."
        return f"{message} {body[:2000]}" if body else message, None, exc.response.status_code
    return "Не удалось связаться с СБИС или обработать его ответ. Попробуйте позже.", None, 502


def _log_error(exc, operation):
    if isinstance(exc, SabyAPIError):
        logger.error(
            "Ошибка СБИС: operation=%s method=%s status=%s code=%s type=%s message=%s details=%s",
            operation, exc.method, exc.http_status, exc.code,
            exc.error_type, exc.message, exc.details,
        )
    elif isinstance(exc, httpx.HTTPStatusError):
        logger.error("HTTP-ошибка СБИС: operation=%s status=%s body=%s",
                     operation, exc.response.status_code, exc.response.text[:2000])
    else:
        logger.exception("Ошибка взаимодействия с СБИС: operation=%s", operation)


def _parse_filter_datetime(value: str) -> datetime:
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    return timezone.make_aware(parsed, timezone.get_current_timezone())


def _parse_filter_amount(value: str) -> Decimal | None:
    if not value:
        return None

    try:
        amount = Decimal(value.replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError("Укажите корректную сумму в фильтре по сумме.") from exc

    if not amount.is_finite() or amount < 0:
        raise ValueError("Сумма должна быть неотрицательным числом.")

    return amount


def _parse_filter_inn(value: str) -> str | None:
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or len(value) not in (10, 12):
        raise ValueError("ИНН должен содержать 10 цифр для организации или 12 цифр для ИП.")
    return value


def _parse_filter_kpp(value: str) -> str | None:
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or len(value) != 9:
        raise ValueError("КПП должен содержать 9 цифр.")
    return value


def _get_counterparty_filter(
    inn_value: str,
    kpp_value: str,
) -> tuple[str | None, str | None]:
    inn = _parse_filter_inn(inn_value)
    kpp = _parse_filter_kpp(kpp_value)

    if kpp and not inn:
        raise ValueError("Для фильтра по КПП необходимо указать ИНН организации.")
    if kpp and len(inn) != 10:
        raise ValueError("КПП можно указать только вместе с 10-значным ИНН организации.")

    return inn, kpp


def _format_saby_datetime(value: datetime) -> str:
    return timezone.localtime(value).strftime("%d.%m.%Y %H.%M.%S")


def _get_saby_token(request) -> str:
    return request.user.saby_connection.get_access_token()


@api_login_required
def index(request):
    return render(request, "documents/index.html")


@api_login_required
def organizations(request):
    context = {"organizations": []}
    status = 200
    try:
        context["organizations"] = async_to_sync(get_organizations)(
            _get_saby_token(request), {"Фильтр": {}}
        )
    except (SabyAPIError, SabyResponseError, httpx.HTTPError) as exc:
        _log_error(exc, "get_organizations")
        context["error_message"], context["error_details"], status = _error_context(exc)
    return render(request, "documents/organizations.html", context, status=status)


@api_login_required
@require_GET
def events(request):
    from_value = request.GET.get("from_datetime", "").strip()
    to_value = request.GET.get("to_datetime", "").strip()
    amount_min_value = request.GET.get("amount_min", "").strip()
    amount_max_value = request.GET.get("amount_max", "").strip()
    counterparty_inn_value = request.GET.get("counterparty_inn", "").strip()
    counterparty_kpp_value = request.GET.get("counterparty_kpp", "").strip()
    event_id = request.GET.get("last_event_id", "").strip() or None
    event_datetime = request.GET.get("last_event_datetime", "").strip() or None

    try:
        # Для нового поиска начало по умолчанию — месяц назад.
        # При пагинации сохраняем именно исходное начало фильтра.
        if from_value:
            start = _parse_filter_datetime(from_value)
        else:
            start = timezone.now() - timedelta(days=30)

        end = _parse_filter_datetime(to_value) if to_value else None
        amount_min = _parse_filter_amount(amount_min_value)
        amount_max = _parse_filter_amount(amount_max_value)
        counterparty_inn, counterparty_kpp = _get_counterparty_filter(
            counterparty_inn_value,
            counterparty_kpp_value,
        )

        if end and end < start:
            raise ValueError("Конец периода раньше его начала.")
        if amount_min is not None and amount_max is not None and amount_min > amount_max:
            raise ValueError("Минимальная сумма не может быть больше максимальной.")

    except ValueError as exc:
        context = {
            "events": [],
            "has_more": False,
            "last_event_id": None,
            "last_event_datetime": None,
            "from_datetime": from_value,
            "to_datetime": to_value,
            "amount_min": amount_min_value,
            "amount_max": amount_max_value,
            "counterparty_inn": counterparty_inn_value,
            "counterparty_kpp": counterparty_kpp_value,
            "error_message": str(exc) or "Проверьте параметры фильтра.",
        }
        template = (
            "documents/partials/_events.html"
            if request.headers.get("HX-Request-Type") == "partial"
            else "documents/events.html"
        )
        return render(request, template, context, status=400)

    from_datetime = timezone.localtime(start).strftime("%Y-%m-%dT%H:%M")
    to_datetime = timezone.localtime(end).strftime("%Y-%m-%dT%H:%M") if end else ""

    filters = EventsFilter(
        from_datetime=_format_saby_datetime(start),
        to_datetime=_format_saby_datetime(end) if end else None,
        last_event_datetime=event_datetime,
        last_event_id=event_id,
        amount_min=amount_min,
        amount_max=amount_max,
        counterparty_inn=counterparty_inn,
        counterparty_kpp=counterparty_kpp,
    )

    try:
        data = async_to_sync(get_events)(_get_saby_token(request), filters)
        status = 200
    except (SabyAPIError, SabyResponseError, httpx.HTTPError) as exc:
        _log_error(exc, "get_events")
        message, details, status = _error_context(exc)
        data = {
            "events": [],
            "has_more": False,
            "last_event_id": None,
            "last_event_datetime": None,
            "error_message": message,
            "error_details": details,
        }

    context = {
        "events": data.get("events", []),
        "has_more": data.get("has_more", False),
        "last_event_id": data.get("last_event_id"),
        "last_event_datetime": data.get("last_event_datetime"),
        "error_message": data.get("error_message"),
        "error_details": data.get("error_details"),
        "from_datetime": from_datetime,
        "to_datetime": to_datetime,
        "amount_min": amount_min_value,
        "amount_max": amount_max_value,
        "counterparty_inn": counterparty_inn_value,
        "counterparty_kpp": counterparty_kpp_value,
        "is_pagination": bool(event_id),
    }

    # Restore approval state from the database when the document list is
    # rendered again (including after a full page reload).
    document_ids = [event.get("id") for event in context["events"] if event.get("id")]
    if document_ids:
        connection = SabyConnection.objects.filter(user=request.user).first()
        if connection:
            approval_items = (
                ApprovalItem.objects
                .filter(connection=connection, document_id__in=document_ids)
                .order_by("-created_at")
            )
            latest_by_document = {}
            status_priority = {
                ApprovalItem.Status.QUEUED: 5,
                ApprovalItem.Status.RUNNING: 5,
                ApprovalItem.Status.PENDING: 5,
                ApprovalItem.Status.SUCCEEDED: 4,
                ApprovalItem.Status.OVERDUE: 3,
                ApprovalItem.Status.UNKNOWN: 2,
                ApprovalItem.Status.FAILED: 1,
            }
            for approval_item in approval_items:
                current = latest_by_document.get(approval_item.document_id)
                # A pending request or a confirmed success must win over a
                # later duplicate attempt rejected by Saby.
                if (
                    current is None
                    or status_priority.get(approval_item.status, 0)
                    > status_priority.get(current.status, 0)
                ):
                    latest_by_document[approval_item.document_id] = approval_item
            for event in context["events"]:
                event["approval_item"] = latest_by_document.get(event.get("id"))
    template = (
        "documents/partials/_events.html"
        if request.headers.get("HX-Request-Type") == "partial"
        else "documents/events.html"
    )
    return render(request, template, context, status=status)


@api_login_required
@require_POST
def approve_document(request):
    document_id = request.POST.get("document_id", "").strip()
    if not document_id:
        return render(request, "documents/partials/_approve_result.html", {
            "success": False,
            "message": "Не указан идентификатор документа.",
            "details": None,
        }, status=400)

    connection = SabyConnection.objects.filter(user=request.user).first()
    if connection is None:
        return render(request, "documents/partials/_approve_result.html", {
            "success": False,
            "message": "Подключение Saby устарело. Отключите и подключите Saby заново.",
            "document_id": document_id,
            "details": None,
        }, status=409)

    try:
        with transaction.atomic():
            run = ApprovalRun.objects.create(
                user=request.user,
                connection=connection,
                trigger=ApprovalRun.Trigger.MANUAL,
            )
            item = ApprovalItem.objects.create(
                run=run,
                connection=connection,
                document_id=document_id,
            )
    except IntegrityError:
        active_item = ApprovalItem.objects.filter(
            connection=connection,
            document_id=document_id,
            status__in=(
                ApprovalItem.Status.QUEUED,
                ApprovalItem.Status.RUNNING,
                ApprovalItem.Status.PENDING,
            ),
        ).first()
        if active_item:
            return render(request, "documents/partials/_approve_result.html", {
                "queued": True,
                "item_id": active_item.pk,
                "message": "Запрос на подписание уже принят. Ожидаем результат от Saby.",
                "document_id": document_id,
                "action_label": "Отправлено на подписание",
                "details": None,
            }, status=202)
        raise

    try:
        approve_document_task(item.pk)
    except Exception:
        logger.exception("Не удалось поставить утверждение документа %s в очередь", document_id)
        item.status = ApprovalItem.Status.FAILED
        item.message = "Не удалось поставить задачу в очередь. Повторите попытку позже."
        item.save(update_fields=["status", "message", "updated_at"])
        run.status = ApprovalRun.Status.FAILED
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "finished_at"])
        return render(request, "documents/partials/_approve_result.html", {
            "success": False,
            "message": item.message,
            "document_id": document_id,
            "details": None,
        }, status=503)

    return render(request, "documents/partials/_approve_result.html", {
        "queued": True,
        "item_id": item.pk,
        "message": "Задача утверждения поставлена в очередь. Результат появится после обработки.",
        "document_id": document_id,
        "action_label": "Отправлено на подписание",
        "details": None,
    }, status=202)


@login_required
@require_GET
def approval_status(request, item_id: int):
    item = get_object_or_404(
        ApprovalItem.objects.select_related("run"),
        pk=item_id,
        run__user=request.user,
    )

    # Keep the user-facing timeout accurate even if the periodic Huey task
    # has not run yet (or the worker is temporarily unavailable).
    timeout = timedelta(minutes=settings.SABY_APPROVAL_TIMEOUT_MINUTES)
    if (
        item.status == ApprovalItem.Status.PENDING
        and item.accepted_at
        and item.accepted_at <= timezone.now() - timeout
    ):
        item.status = ApprovalItem.Status.OVERDUE
        item.message = "Saby пока не подтвердил подписание за отведённое время. Проверьте документ в Saby."
        item.save(update_fields=["status", "message", "updated_at"])
        _refresh_run_status(item.run_id)

    if item.status in (ApprovalItem.Status.QUEUED, ApprovalItem.Status.RUNNING):
        context = {
            "queued": True,
            "item_id": item.pk,
            "document_id": item.document_id,
            "action_label": "Отправлено на подписание",
            "message": (
                "Задача находится в очереди."
                if item.status == ApprovalItem.Status.QUEUED
                else "Выполняется утверждение документа в Saby…"
            ),
        }
    elif item.status == ApprovalItem.Status.SUCCEEDED:
        context = {
            "success": True,
            "message": item.message,
            "document_id": item.document_id,
            "action_label": "Подписан",
            "action_success": True,
        }
    elif item.status in (ApprovalItem.Status.PENDING, ApprovalItem.Status.OVERDUE):
        context = {
            "pending": True,
            "item_id": item.pk,
            "message": item.message,
            "document_id": item.document_id,
            "action_label": "Отправлено на подписание",
            "overdue": item.status == ApprovalItem.Status.OVERDUE,
        }
    else:
        context = {
            "success": False,
            "message": item.message,
            "details": item.details,
            "document_id": item.document_id,
            "action_label": (
                "Не удалось отправить"
                if item.status == ApprovalItem.Status.FAILED
                else "Требует проверки"
            ),
        }

    return render(
        request,
        "documents/partials/_approve_result.html",
        context,
    )


@login_required
@require_GET
def approval_items(request):
    """Показывает операции, требующие внимания пользователя."""
    items = (
        ApprovalItem.objects
        .filter(
            run__user=request.user,
            status__in=(
                ApprovalItem.Status.PENDING,
                ApprovalItem.Status.OVERDUE,
                ApprovalItem.Status.FAILED,
                ApprovalItem.Status.UNKNOWN,
            ),
        )
        .select_related("run")
        .order_by("-created_at")
    )
    return render(request, "documents/approval_items.html", {"items": items})



@api_login_required
@require_GET
def approval_rules(request):
    rules = (
        ApprovalRule.objects
        .filter(connection__user=request.user)
        .order_by("-created_at")
    )
    return render(request, "documents/approval_rules.html", {"rules": rules})


@api_login_required
def approval_rule_create(request):
    connection = get_object_or_404(SabyConnection, user=request.user)
    form = ApprovalRuleForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        rule = form.save(commit=False)
        rule.connection = connection
        rule.is_active = False
        rule.next_run_at = timezone.now()
        rule.save()
        return redirect("documents:rules")
    return render(request, "documents/approval_rule_form.html", {
        "form": form,
        "rule": None,
    })


@api_login_required
def approval_rule_edit(request, rule_id: int):
    rule = get_object_or_404(
        ApprovalRule,
        pk=rule_id,
        connection__user=request.user,
    )
    form = ApprovalRuleForm(request.POST if request.method == "POST" else None, instance=rule)
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("documents:rules")
    return render(request, "documents/approval_rule_form.html", {
        "form": form,
        "rule": rule,
    })


@api_login_required
@require_POST
def approval_rule_toggle(request, rule_id: int):
    rule = get_object_or_404(
        ApprovalRule,
        pk=rule_id,
        connection__user=request.user,
    )
    desired_state = request.POST.get("is_active")
    if desired_state not in ("true", "false"):
        return redirect("documents:rules")
    rule.is_active = desired_state == "true"
    if rule.is_active:
        # The minute dispatcher will pick up the rule on its next tick.
        rule.next_run_at = timezone.now()
    rule.save(update_fields=["is_active", "next_run_at", "updated_at"])
    return redirect("documents:rules")


@api_login_required
@require_GET
def approval_rule_runs(request, rule_id: int):
    rule = get_object_or_404(
        ApprovalRule,
        pk=rule_id,
        connection__user=request.user,
    )
    runs = (
        ApprovalRun.objects
        .filter(rule=rule)
        .annotate(
            succeeded_count=Count(
                "items",
                filter=Q(items__status=ApprovalItem.Status.SUCCEEDED),
            ),
            pending_count=Count(
                "items",
                filter=Q(items__status__in=(
                    ApprovalItem.Status.PENDING,
                    ApprovalItem.Status.OVERDUE,
                )),
            ),
            failed_count=Count(
                "items",
                filter=Q(items__status__in=(
                    ApprovalItem.Status.FAILED,
                    ApprovalItem.Status.UNKNOWN,
                )),
            ),
        )
        .prefetch_related(
            Prefetch(
                "items",
                queryset=ApprovalItem.objects.order_by("-created_at"),
            )
        )
        .order_by("-created_at")
    )
    return render(request, "documents/approval_rule_runs.html", {
        "rule": rule,
        "runs": runs,
    })
