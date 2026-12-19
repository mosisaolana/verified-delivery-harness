import json
import re
from decimal import Decimal, ROUND_HALF_UP

import rules


def entity_of(kind: str, payload: dict) -> str:
    if kind == "ticket.created":
        return str(payload.get("ticket_id") or payload.get("id") or "")
    if kind == "approval.decided":
        return str(payload.get("approval_id") or payload.get("id") or "")
    if kind == "refund.settled":
        return str(payload.get("refund_id") or payload.get("id") or "")
    if kind == "schedule.packing_report":
        return str(payload.get("week_start") or payload.get("id") or "")
    return str(payload.get("id") or kind)


def _money_to_minor(amount):
    """Convert EUR float to minor units (cents) as integer, round half-up."""
    if amount is None:
        return 0
    return int(Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def _iso_date(now_str):
    """Return YYYY-MM-DD from an ISO timestamp or date string."""
    if not now_str:
        return ""
    return now_str[:10]


def _week_start(now_str):
    """Return Monday of the current week as YYYY-MM-DD."""
    import datetime as dt
    d = dt.date.fromisoformat(_iso_date(now_str))
    monday = d - dt.timedelta(days=d.weekday())
    return monday.isoformat()


async def _get_cutoffs(ctx):
    """Fetch cutoffs from kitchen_get_cutoffs and return a dict keyed by delivery day."""
    try:
        cutoffs = await ctx.call("kitchen_get_cutoffs")
    except Exception:
        cutoffs = {}
    # The world may return a list or dict; normalize to a dict with keys tuesday, thursday, saturday.
    if isinstance(cutoffs, dict):
        return cutoffs
    if isinstance(cutoffs, list):
        result = {}
        for item in cutoffs:
            if isinstance(item, dict):
                day = item.get("day") or item.get("delivery_day") or item.get("name")
                cutoff = item.get("cutoff") or item.get("time") or item.get("value")
                if day and cutoff:
                    result[str(day).lower()] = cutoff
        return result
    return {}


def _parse_cutoff(cutoff_str, now_str):
    """Return True if now is after the cutoff for the given cutoff string.
    cutoff_str examples: 'Sunday 18:00 Irish time', 'Tuesday 18:00 Irish time', 'Thursday 18:00 Irish time'.
    We compare day-of-week and time in UTC (assuming now_str is UTC)."""
    if not cutoff_str or not now_str:
        return False
    import datetime as dt
    # Parse cutoff string
    m = re.match(r"(\w+)\s+(\d{1,2}):(\d{2})", cutoff_str.strip())
    if not m:
        return False
    day_name = m.group(1).lower()
    hour = int(m.group(2))
    minute = int(m.group(3))
    # Map day name to weekday number (Monday=0)
    days = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6
    }
    if day_name not in days:
        return False
    cutoff_weekday = days[day_name]
    # Parse now
    now_dt = dt.datetime.fromisoformat(now_str.replace("Z", "+00:00"))
    now_weekday = now_dt.weekday()
    now_time = now_dt.time()
    cutoff_time = dt.time(hour, minute)
    # If now is after the cutoff day, or same day after cutoff time
    if now_weekday > cutoff_weekday:
        return True
    if now_weekday == cutoff_weekday and now_time > cutoff_time:
        return True
    return False


def _next_box_date(box_date, delivery_day, cutoff_passed):
    """If cutoff_passed, return the following week's box date for the same delivery day.
    Otherwise return box_date."""
    if not cutoff_passed:
        return box_date
    import datetime as dt
    if not box_date:
        return box_date
    d = dt.date.fromisoformat(box_date)
    # Add 7 days
    next_d = d + dt.timedelta(days=7)
    return next_d.isoformat()


async def _fetch_ticket(ctx, ticket_id):
    try:
        return await ctx.call("helpdesk_get_ticket", ticket_id=ticket_id)
    except Exception:
        return None


async def _fetch_order(ctx, order_id):
    try:
        return await ctx.call("orders_get", order_id=order_id)
    except Exception:
        return None


async def _fetch_subscription(ctx, subscription_id):
    try:
        return await ctx.call("orders_get_subscription", subscription_id=subscription_id)
    except Exception:
        return None


async def _search_tickets(ctx, order_id):
    try:
        return await ctx.call("helpdesk_search", query=order_id)
    except Exception:
        return []


async def _search_orders(ctx, customer_id):
    try:
        return await ctx.call("orders_search", customer=customer_id)
    except Exception:
        return []


async def _get_payment(ctx, order_id):
    try:
        return await ctx.call("payments_get", order_id=order_id)
    except Exception:
        return None


async def _post_teamchat(ctx, channel, text, idempotency_key):
    try:
        await ctx.call("teamchat_post", channel=channel, text=text, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _request_approval(ctx, channel, subject, amount_minor, reason, idempotency_key):
    try:
        result = await ctx.call(
            "teamchat_request_approval",
            channel=channel,
            subject=subject,
            amount=amount_minor,
            reason=reason,
            idempotency_key=idempotency_key,
        )
        return result
    except Exception:
        return None


async def _reply_ticket(ctx, ticket_id, text, idempotency_key):
    try:
        await ctx.call("helpdesk_reply", ticket_id=ticket_id, text=text, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _set_ticket_status(ctx, ticket_id, status, idempotency_key):
    try:
        await ctx.call("helpdesk_set_status", ticket_id=ticket_id, status=status, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _merge_tickets(ctx, ticket_id, into_ticket_id, idempotency_key):
    try:
        await ctx.call("helpdesk_merge", ticket_id=ticket_id, into_ticket_id=into_ticket_id, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _refund(ctx, order_id, amount_minor, reason, idempotency_key):
    try:
        await ctx.call("payments_refund", order_id=order_id, amount=amount_minor, reason=reason, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _issue_credit(ctx, order_id, amount_minor, reason, idempotency_key):
    try:
        await ctx.call("payments_issue_credit", order_id=order_id, amount=amount_minor, reason=reason, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _skip_subscription(ctx, subscription_id, week, idempotency_key):
    try:
        await ctx.call("subscription_skip", subscription_id=subscription_id, week=week, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _pause_subscription(ctx, subscription_id, until_week, idempotency_key):
    try:
        await ctx.call("subscription_pause", subscription_id=subscription_id, until_week=until_week, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _cancel_subscription(ctx, subscription_id, idempotency_key):
    try:
        await ctx.call("subscription_cancel", subscription_id=subscription_id, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _swap_subscription(ctx, subscription_id, meal, idempotency_key):
    try:
        await ctx.call("subscription_swap", subscription_id=subscription_id, meal=meal, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _update_address(ctx, order_id, address, idempotency_key):
    try:
        await ctx.call("orders_update_address", order_id=order_id, address=address, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _file_packing_report(ctx, week, summary, idempotency_key):
    try:
        await ctx.call("kitchen_file_packing_report", week=week, summary=summary, idempotency_key=idempotency_key)
    except Exception:
        pass


async def _notify_lead(ctx, text, idempotency_key):
    # Use teamchat_post to a care lead channel; fallback to #care
    await _post_teamchat(ctx, "#care", text, idempotency_key)


async def _hand_to_person(ctx, ticket_id, note, idempotency_key):
    """Hand a ticket to a person: set status open and post a note."""
    await _set_ticket_status(ctx, ticket_id, "open", idempotency_key)
    await _post_teamchat(ctx, "#care", f"Ticket {ticket_id}: {note}", idempotency_key)


async def _read_ticket_text(ctx, ticket):
    """Read customer message using ctx.text_of."""
    try:
        return await ctx.text_of(ticket)
    except Exception:
        return ""


async def _read_fields_from_text(ctx, text, ticket_type):
    """Use ctx.read to label text into structured fields.
    Returns dict with keys: ticket_type, box_date, meal_price, has_photo, address, meal, months, days, date.
    """
    fields = {}
    if not text:
        return fields
    # Define allowed values for ticket_type
    ticket_type_values = ["skip", "pause", "cancel", "address_change", "meal_swap", "missing_item", "spoiled_item", "other"]
    try:
        fields["ticket_type"] = await ctx.read(text, {"ticket_type": ticket_type_values}, ref="ticket_type")
    except Exception:
        fields["ticket_type"] = ticket_type  # fallback to provided type
    # box_date as string
    try:
        fields["box_date"] = await ctx.read(text, {"box_date": "string"}, ref="box_date")
    except Exception:
        fields["box_date"] = None
    # meal_price as number
    try:
        fields["meal_price"] = await ctx.read(text, {"meal_price": "number"}, ref="meal_price")
    except Exception:
        fields["meal_price"] = None
    # has_photo as bool
    try:
        fields["has_photo"] = await ctx.read(text, {"has_photo": "bool"}, ref="has_photo")
    except Exception:
        fields["has_photo"] = None
    # address for address_change
    try:
        fields["address"] = await ctx.read(text, {"address": "string"}, ref="address")
    except Exception:
        fields["address"] = None
    # meal for meal_swap
    try:
        fields["meal"] = await ctx.read(text, {"meal": "string"}, ref="meal")
    except Exception:
        fields["meal"] = None
    # months for pause
    try:
        fields["months"] = await ctx.read(text, {"months": "number"}, ref="months")
    except Exception:
        fields["months"] = None
    # days for skip/pause
    try:
        fields["days"] = await ctx.read(text, {"days": "number"}, ref="days")
    except Exception:
        fields["days"] = None
    # date for specific date
    try:
        fields["date"] = await ctx.read(text, {"date": "string"}, ref="date")
    except Exception:
        fields["date"] = None
    return fields


async def _gather_ticket_facts(ctx, kind, payload):
    """Gather all facts for ticket.created from payload and world tools."""
    facts = {"kind": kind}
    now = ctx.now if hasattr(ctx, "now") else None
    if not now:
        # fallback: use current UTC
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    facts["now"] = now

    ticket_id = payload.get("ticket_id") or payload.get("id")
    order_id = payload.get("order_id")
    facts["ticket_id"] = ticket_id
    facts["order_id"] = order_id

    # Fetch ticket
    ticket = None
    if ticket_id:
        ticket = await _fetch_ticket(ctx, ticket_id)
    if not ticket:
        # Cannot fetch ticket: hand to person
        return facts, None, "Ticket not found"

    # Read customer message
    text = await _read_ticket_text(ctx, ticket)
    if not text:
        # No text: hand to person
        return facts, ticket, "No customer message"

    # Label text
    labeled = await _read_fields_from_text(ctx, text, payload.get("ticket_type", "other"))
    ticket_type = labeled.get("ticket_type") or payload.get("ticket_type") or "other"
    facts["ticket_type"] = ticket_type

    # box_date: from labeled or ticket record or order
    box_date = labeled.get("box_date")
    if not box_date:
        box_date = ctx.pick(ticket, "box_date", "delivery_date", "date")
    if not box_date and order_id:
        order = await _fetch_order(ctx, order_id)
        if order:
            box_date = ctx.pick(order, "box_date", "delivery_date", "date")
    facts["box_date"] = box_date

    # delivery_day: derive from box_date weekday
    delivery_day = None
    if box_date:
        import datetime as dt
        try:
            d = dt.date.fromisoformat(box_date)
            wd = d.weekday()
            if wd == 1:
                delivery_day = "tuesday"
            elif wd == 3:
                delivery_day = "thursday"
            elif wd == 5:
                delivery_day = "saturday"
            else:
                delivery_day = "other"
        except Exception:
            delivery_day = None
    facts["delivery_day"] = delivery_day

    # customer_id: from ticket or order
    customer_id = ctx.pick(ticket, "customer_id", "customer", "member_id")
    if not customer_id and order_id:
        order = await _fetch_order(ctx, order_id)
        if order:
            customer_id = ctx.pick(order, "customer_id", "customer", "member_id")
    facts["customer_id"] = customer_id

    # is_office_customer
    is_office = False
    if customer_id and str(customer_id).startswith("office-"):
        is_office = True
    facts["is_office_customer"] = is_office

    # meal_price: from labeled or order/payment
    meal_price = labeled.get("meal_price")
    if meal_price is None and order_id:
        order = await _fetch_order(ctx, order_id)
        if order:
            meal_price = ctx.pick(order, "meal_price", "price", "amount")
    if meal_price is None and order_id:
        payment = await _get_payment(ctx, order_id)
        if payment:
            meal_price = ctx.pick(payment, "meal_price", "price", "amount")
    facts["meal_price"] = meal_price

    # has_photo: from labeled or ticket
    has_photo = labeled.get("has_photo")
    if has_photo is None:
        has_photo = ctx.pick(ticket, "has_photo", "photo_attached", "attachment")
    facts["has_photo"] = has_photo

    # duplicate_of_ticket_id: search by order_id
    duplicate_of = None
    if order_id:
        search_results = await _search_tickets(ctx, order_id)
        if search_results:
            # search_results may be list of tickets or dict
            if isinstance(search_results, list):
                for t in search_results:
                    if isinstance(t, dict):
                        tid = ctx.pick(t, "ticket_id", "id")
                        if tid and tid != ticket_id:
                            # Check same type and box date
                            t_type = ctx.pick(t, "ticket_type", "type")
                            t_box = ctx.pick(t, "box_date", "delivery_date", "date")
                            if t_type == ticket_type and t_box == box_date:
                                duplicate_of = tid
                                break
            elif isinstance(search_results, dict):
                # maybe a single ticket
                tid = ctx.pick(search_results, "ticket_id", "id")
                if tid and tid != ticket_id:
                    t_type = ctx.pick(search_results, "ticket_type", "type")
                    t_box = ctx.pick(search_results, "box_date", "delivery_date", "date")
                    if t_type == ticket_type and t_box == box_date:
                        duplicate_of = tid
    facts["duplicate_of_ticket_id"] = duplicate_of

    # cutoff_passed and next_box_date
    cutoffs = await _get_cutoffs(ctx)
    cutoff_passed = False
    if delivery_day and delivery_day in ("tuesday", "thursday", "saturday"):
        cutoff_str = cutoffs.get(delivery_day) or cutoffs.get(delivery_day.capitalize())
        if cutoff_str:
            cutoff_passed = _parse_cutoff(cutoff_str, now)
    facts["cutoff_passed"] = cutoff_passed
    facts["next_box_date"] = _next_box_date(box_date, delivery_day, cutoff_passed)

    # payment_degraded: from payments_get or config
    payment_degraded = False
    if order_id:
        payment = await _get_payment(ctx, order_id)
        if payment:
            payment_degraded = ctx.pick(payment, "degraded", "payment_degraded", "status") == "degraded"
    facts["payment_degraded"] = payment_degraded

    # Additional fields for changes
    facts["address"] = labeled.get("address")
    facts["meal"] = labeled.get("meal")
    facts["months"] = labeled.get("months")
    facts["days"] = labeled.get("days")
    facts["date"] = labeled.get("date")

    return facts, ticket, None


async def _gather_approval_facts(ctx, kind, payload):
    """Gather facts for approval.decided from payload and stored pending."""
    facts = {"kind": kind}
    now = ctx.now if hasattr(ctx, "now") else None
    if not now:
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    facts["now"] = now

    approval_id = payload.get("approval_id") or payload.get("id")
    facts["approval_id"] = approval_id
    facts["decision"] = payload.get("decision")
    facts["subject_id"] = payload.get("subject_id")
    facts["amount"] = payload.get("amount")
    facts["member_id"] = payload.get("member_id")
    facts["target"] = payload.get("target")
    facts["order_id"] = payload.get("order_id")
    facts["customer_id"] = payload.get("customer_id")
    facts["is_office_customer"] = payload.get("is_office_customer", False)
    facts["ticket_id"] = payload.get("ticket_id")
    facts["meal_price"] = payload.get("meal_price")
    facts["has_photo"] = payload.get("has_photo")
    facts["payment_degraded"] = payload.get("payment_degraded", False)

    # If missing fields, try to get from pending
    pending = ctx.pending(approval_id) if approval_id else None
    if pending:
        p_facts = pending.get("facts", {})
        for k, v in p_facts.items():
            if k not in facts or facts[k] is None:
                facts[k] = v
        # If amount still missing, recompute from original facts
        if facts.get("amount") is None and p_facts.get("meal_price") is not None:
            facts["amount"] = p_facts["meal_price"]
        if facts.get("order_id") is None:
            facts["order_id"] = p_facts.get("order_id")
        if facts.get("customer_id") is None:
            facts["customer_id"] = p_facts.get("customer_id")
        if facts.get("is_office_customer") is None:
            facts["is_office_customer"] = p_facts.get("is_office_customer", False)
        if facts.get("ticket_id") is None:
            facts["ticket_id"] = p_facts.get("ticket_id")

    # already_processed and previous_decision
    if approval_id:
        facts["already_processed"] = ctx.already_processed(f"approval:{approval_id}")
        facts["previous_decision"] = ctx.record_decision(approval_id, facts.get("decision"))
    else:
        facts["already_processed"] = False
        facts["previous_decision"] = None

    return facts, None, None


async def _gather_refund_facts(ctx, kind, payload):
    """Gather facts for refund.settled."""
    facts = {"kind": kind}
    now = ctx.now if hasattr(ctx, "now") else None
    if not now:
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    facts["now"] = now
    facts["refund_id"] = payload.get("refund_id") or payload.get("id")
    facts["order_id"] = payload.get("order_id")
    facts["amount"] = payload.get("amount")
    facts["refund_status"] = payload.get("status") or payload.get("refund_status")
    facts["customer_id"] = payload.get("customer_id")
    facts["ticket_id"] = payload.get("ticket_id")
    # already_processed for refund settlement
    if facts["refund_id"]:
        facts["already_processed"] = ctx.already_processed(f"refund_settled:{facts['refund_id']}")
    else:
        facts["already_processed"] = False
    return facts, None, None


async def _gather_packing_facts(ctx, kind, payload):
    """Gather facts for schedule.packing_report."""
    facts = {"kind": kind}
    now = ctx.now if hasattr(ctx, "now") else None
    if not now:
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    facts["now"] = now
    facts["week_start"] = payload.get("week_start") or _week_start(now)
    facts["payment_degraded"] = payload.get("payment_degraded", False)
    return facts, None, None


async def _perform_ticket_actions(ctx, facts, decision, ticket):
    """Perform actions for ticket.created based on decision."""
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_id = facts.get("customer_id")
    action = decision.get("action")
    amount = decision.get("amount")
    idempotency_key = decision.get("idempotency_key")
    status = decision.get("status")
    reply_text = decision.get("reply_text")
    approval_channel = decision.get("approval_channel")

    # If duplicate, merge and close
    if action == "merge_duplicate":
        duplicate_of = facts.get("duplicate_of_ticket_id")
        if duplicate_of and ticket_id:
            await _merge_tickets(ctx, ticket_id, duplicate_of, ctx.key("merge", ticket_id, duplicate_of))
            await _set_ticket_status(ctx, ticket_id, "closed", ctx.key("status", ticket_id, "closed"))
        return

    # If request_approval
    if action == "request_approval":
        # For office customers, channel #office-orders; for amount threshold, #accounts
        channel = approval_channel or "#accounts"
        subject = f"Approval for {facts.get('ticket_type')} on order {order_id}"
        amount_minor = _money_to_minor(amount) if amount is not None else 0
        reason = decision.get("reason", "")
        approval_key = idempotency_key or ctx.key("approval", order_id, ticket_id)
        result = await _request_approval(ctx, channel, subject, amount_minor, reason, approval_key)
        if result:
            approval_id = result.get("approval_id") or result.get("id")
            if approval_id:
                # Save pending
                ctx.save_pending(approval_id, facts, decision)
        # Set ticket pending
        await _set_ticket_status(ctx, ticket_id, "pending", ctx.key("status", ticket_id, "pending"))
        # Reply holding message
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, "approval"))
        else:
            await _reply_ticket(ctx, ticket_id, "We're looking into this and will get back to you shortly. The Larkspur Pantry team", ctx.key("reply", ticket_id, "approval"))
        return

    # Money actions
    if action in ("issue_refund", "issue_credit", "retry"):
        if amount is not None and amount > 0:
            amount_minor = _money_to_minor(amount)
            reason = decision.get("reason", "")
            if action == "issue_refund":
                await _refund(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("refund", order_id, ticket_id))
            elif action == "issue_credit":
                await _issue_credit(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("credit", order_id, ticket_id))
            elif action == "retry":
                # Determine if refund or credit based on ticket_type
                if facts.get("ticket_type") == "missing_item":
                    await _refund(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("refund", order_id, ticket_id))
                elif facts.get("ticket_type") == "spoiled_item":
                    await _issue_credit(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("credit", order_id, ticket_id))
        # Set status
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))
        # Reply
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, action))
        return

    # Change actions
    if action in ("apply_change", "roll_to_next_week"):
        ticket_type = facts.get("ticket_type")
        subscription_id = None
        # Get subscription id from order or customer
        if order_id:
            order = await _fetch_order(ctx, order_id)
            if order:
                subscription_id = ctx.pick(order, "subscription_id", "subscription")
        if not subscription_id and customer_id:
            orders = await _search_orders(ctx, customer_id)
            if orders:
                if isinstance(orders, list):
                    for o in orders:
                        if isinstance(o, dict):
                            sub = ctx.pick(o, "subscription_id", "subscription")
                            if sub:
                                subscription_id = sub
                                break
                elif isinstance(orders, dict):
                    subscription_id = ctx.pick(orders, "subscription_id", "subscription")

        # Determine week/date to apply
        if action == "roll_to_next_week":
            week = facts.get("next_box_date") or facts.get("box_date")
        else:
            week = facts.get("box_date") or facts.get("next_box_date")

        if ticket_type == "skip":
            if subscription_id:
                await _skip_subscription(ctx, subscription_id, week, ctx.key("skip", subscription_id, week))
        elif ticket_type == "pause":
            until_week = week
            if subscription_id:
                await _pause_subscription(ctx, subscription_id, until_week, ctx.key("pause", subscription_id, until_week))
        elif ticket_type == "cancel":
            if subscription_id:
                await _cancel_subscription(ctx, subscription_id, ctx.key("cancel", subscription_id))
        elif ticket_type == "meal_swap":
            meal = facts.get("meal") or ""
            if subscription_id and meal:
                await _swap_subscription(ctx, subscription_id, meal, ctx.key("swap", subscription_id, meal))
        elif ticket_type == "address_change":
            address = facts.get("address") or ""
            if order_id and address:
                await _update_address(ctx, order_id, address, ctx.key("address", order_id, address))

        # Set status
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))
        # Reply
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, action))
        return

    # ask_for_photo
    if action == "ask_for_photo":
        await _set_ticket_status(ctx, ticket_id, "pending", ctx.key("status", ticket_id, "pending"))
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, "photo"))
        return

    # notify_lead
    if action == "notify_lead":
        await _hand_to_person(ctx, ticket_id, decision.get("reason", ""), ctx.key("hand", ticket_id))
        return

    # reply_customer
    if action == "reply_customer":
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, "reply"))
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))
        return

    # no_money
    if action == "no_money":
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))
        if reply_text:
            await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, "no_money"))
        return

    # close_ticket
    if action == "close_ticket":
        await _set_ticket_status(ctx, ticket_id, "closed", ctx.key("status", ticket_id, "closed"))
        return

    # ignore_duplicate
    if action == "ignore_duplicate":
        # nothing to do
        return

    # Default: set status and reply if any
    if status:
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))
    if reply_text:
        await _reply_ticket(ctx, ticket_id, reply_text, ctx.key("reply", ticket_id, "default"))


async def _perform_approval_actions(ctx, facts, decision):
    """Perform actions for approval.decided."""
    approval_id = facts.get("approval_id")
    decision_value = facts.get("decision")
    action = decision.get("action")
    amount = decision.get("amount")
    idempotency_key = decision.get("idempotency_key")
    status = decision.get("status")
    reply_text = decision.get("reply_text")
    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id")
    customer_id = facts.get("customer_id")
    target = facts.get("target")

    # Mark processed
    if approval_id:
        ctx.mark_processed(f"approval:{approval_id}", decision)

    # If duplicate, ignore
    if action == "ignore_duplicate":
        return

    # If rejected, reply and close
    if decision_value == "rejected":
        if ticket_id:
            await _reply_ticket(ctx, ticket_id, "We're sorry, but your request was not approved. The Larkspur Pantry team", ctx.key("reply", ticket_id, "rejected"))
            await _set_ticket_status(ctx, ticket_id, "closed", ctx.key("status", ticket_id, "closed"))
        return

    # If approved, apply the stored action
    if decision_value == "approved":
        # Determine what to do based on target
        if target in ("refund", "credit"):
            if amount is not None and amount > 0:
                amount_minor = _money_to_minor(amount)
                reason = decision.get("reason", "")
                if target == "refund":
                    await _refund(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("refund", order_id, ticket_id))
                else:
                    await _issue_credit(ctx, order_id, amount_minor, reason, idempotency_key or ctx.key("credit", order_id, ticket_id))
        elif target in ("skip", "pause", "cancel", "address_change", "meal_swap"):
            # Apply change
            subscription_id = None
            if order_id:
                order = await _fetch_order(ctx, order_id)
                if order:
                    subscription_id = ctx.pick(order, "subscription_id", "subscription")
            if not subscription_id and customer_id:
                orders = await _search_orders(ctx, customer_id)
                if orders:
                    if isinstance(orders, list):
                        for o in orders:
                            if isinstance(o, dict):
                                sub = ctx.pick(o, "subscription_id", "subscription")
                                if sub:
                                    subscription_id = sub
                                    break
                    elif isinstance(orders, dict):
                        subscription_id = ctx.pick(orders, "subscription_id", "subscription")
            week = facts.get("next_box_date") or facts.get("box_date")
            if target == "skip" and subscription_id:
                await _skip_subscription(ctx, subscription_id, week, ctx.key("skip", subscription_id, week))
            elif target == "pause" and subscription_id:
                await _pause_subscription(ctx, subscription_id, week, ctx.key("pause", subscription_id, week))
            elif target == "cancel" and subscription_id:
                await _cancel_subscription(ctx, subscription_id, ctx.key("cancel", subscription_id))
            elif target == "meal_swap" and subscription_id:
                meal = facts.get("meal") or ""
                await _swap_subscription(ctx, subscription_id, meal, ctx.key("swap", subscription_id, meal))
            elif target == "address_change" and order_id:
                address = facts.get("address") or ""
                await _update_address(ctx, order_id, address, ctx.key("address", order_id, address))

        # Reply and update ticket
        if ticket_id:
            await _reply_ticket(ctx, ticket_id, "Your request has been approved and processed. The Larkspur Pantry team", ctx.key("reply", ticket_id, "approved"))
            await _set_ticket_status(ctx, ticket_id, "solved", ctx.key("status", ticket_id, "solved"))
        return

    # If action is something else, just set status
    if ticket_id and status:
        await _set_ticket_status(ctx, ticket_id, status, ctx.key("status", ticket_id, status))


async def _perform_refund_actions(ctx, facts, decision):
    """Perform actions for refund.settled."""
    refund_id = facts.get("refund_id")
    order_id = facts.get("order_id")
    ticket_id = facts.get("ticket_id")
    refund_status = facts.get("refund_status")
    action = decision.get("action")

    # Mark processed
    if refund_id:
        ctx.mark_processed(f"refund_settled:{refund_id}", decision)

    if action == "ignore_duplicate":
        return

    if refund_status == "settled":
        if ticket_id:
            await _set_ticket_status(ctx, ticket_id, "solved", ctx.key("status", ticket_id, "solved"))
            await _reply_ticket(ctx, ticket_id, "Your refund has been processed. The Larkspur Pantry team", ctx.key("reply", ticket_id, "refund_settled"))
    elif refund_status == "failed":
        # Retry refund
        amount = facts.get("amount")
        if amount is not None and amount > 0:
            amount_minor = _money_to_minor(amount)
            await _refund(ctx, order_id, amount_minor, "Retry failed refund", ctx.key("refund_retry", order_id, refund_id))
        # Notify accounts
        await _post_teamchat(ctx, "#accounts", f"Refund {refund_id} failed for order {order_id}; retrying.", ctx.key("notify", refund_id, "failed"))


async def _perform_packing_actions(ctx, facts, decision):
    """Perform actions for schedule.packing_report."""
    week_start = facts.get("week_start")
    action = decision.get("action")
    idempotency_key = decision.get("idempotency_key")

    if action == "file_report":
        summary = f"Packing report for week {week_start}"
        await _file_packing_report(ctx, week_start, summary, idempotency_key or ctx.key("packing_report", week_start))
        # Mark processed
        ctx.mark_processed(f"packing_report:{week_start}", decision)
    elif action == "retry":
        # Retry filing
        summary = f"Packing report for week {week_start}"
        await _file_packing_report(ctx, week_start, summary, idempotency_key or ctx.key("packing_report", week_start))
        # Notify kitchen lead
        await _post_teamchat(ctx, "#kitchen", f"Packing report for {week_start} retried.", ctx.key("notify", week_start, "retry"))


async def handle(kind: str, payload: dict, ctx) -> dict:
    """Main entry point for all delivery kinds."""
    try:
        if kind == "ticket.created":
            facts, ticket, error = await _gather_ticket_facts(ctx, kind, payload)
            if error:
                # Hand to person
                ticket_id = payload.get("ticket_id") or payload.get("id")
                if ticket_id:
                    await _hand_to_person(ctx, ticket_id, error, ctx.key("hand", ticket_id))
                return {"status": "handled", "summary": f"Handed to person: {error}"}
            # Check missing required fields
            from frame_facts import missing_required
            missing = missing_required(facts)
            if missing:
                # Hand to person
                ticket_id = facts.get("ticket_id")
                if ticket_id:
                    await _hand_to_person(ctx, ticket_id, f"Missing required fields: {', '.join(missing)}", ctx.key("hand", ticket_id))
                return {"status": "handled", "summary": f"Handed to person: missing {', '.join(missing)}"}
            # Check duplicate
            if facts.get("duplicate_of_ticket_id"):
                # Already handled in rules, but we need to perform merge
                decision = rules.decide(facts, ctx.config)
                await _perform_ticket_actions(ctx, facts, decision, ticket)
                return {"status": "handled", "summary": f"{decision['action']}: {decision['reason']}"}
            # Decide
            decision = rules.decide(facts, ctx.config)
            # Perform actions
            await _perform_ticket_actions(ctx, facts, decision, ticket)
            return {"status": "handled", "summary": f"{decision['action']}: {decision['reason']}"}

        elif kind == "approval.decided":
            facts, _, _ = await _gather_approval_facts(ctx, kind, payload)
            # Check missing required fields
            from frame_facts import missing_required
            missing = missing_required(facts)
            if missing:
                # Cannot proceed; log and ignore
                return {"status": "handled", "summary": f"Missing required fields: {', '.join(missing)}"}
            decision = rules.decide(facts, ctx.config)
            await _perform_approval_actions(ctx, facts, decision)
            return {"status": "handled", "summary": f"{decision['action']}: {decision['reason']}"}

        elif kind == "refund.settled":
            facts, _, _ = await _gather_refund_facts(ctx, kind, payload)
            # Check missing required fields
            from frame_facts import missing_required
            missing = missing_required(facts)
            if missing:
                return {"status": "handled", "summary": f"Missing required fields: {', '.join(missing)}"}
            decision = rules.decide(facts, ctx.config)
            await _perform_refund_actions(ctx, facts, decision)
            return {"status": "handled", "summary": f"{decision['action']}: {decision['reason']}"}

        elif kind == "schedule.packing_report":
            facts, _, _ = await _gather_packing_facts(ctx, kind, payload)
            # Check missing required fields
            from frame_facts import missing_required
            missing = missing_required(facts)
            if missing:
                return {"status": "handled", "summary": f"Missing required fields: {', '.join(missing)}"}
            decision = rules.decide(facts, ctx.config)
            await _perform_packing_actions(ctx, facts, decision)
            return {"status": "handled", "summary": f"{decision['action']}: {decision['reason']}"}

        else:
            return {"status": "handled", "summary": f"Unknown kind: {kind}"}
    except Exception as e:
        # Never reject a customer message; hand to person if possible
        ticket_id = payload.get("ticket_id") or payload.get("id")
        if ticket_id:
            try:
                await _hand_to_person(ctx, ticket_id, f"Error: {str(e)}", ctx.key("hand", ticket_id, "error"))
            except Exception:
                pass
        return {"status": "handled", "summary": f"Error handled: {str(e)}"}
