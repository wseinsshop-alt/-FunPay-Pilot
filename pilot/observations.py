"""Merge independent FunPay reads. A gap in one source never erases its baseline."""

import time
from decimal import Decimal, InvalidOperation

from .inventory import valid_order
from .settings import changed_amounts


def _payout(store, c, snap, now):
    if not store.enabled("payout"):
        return None
    target = store.pget("payout_threshold") or {}
    code = target.get("currency")
    try:
        value = Decimal(str(snap["available_balances"][code]))
        threshold = Decimal(str(target["amount"]))
        if not value.is_finite() or not threshold.is_finite() or threshold <= 0 or value < 0:
            return None
    except (InvalidOperation, KeyError, TypeError):
        return None
    above = value >= threshold
    previous = store.pget("above_threshold")
    store.pset("above_threshold", above)
    if above and not previous:
        c.execute(
            """INSERT INTO operations(account,plugin,subject,seq,started,state,updated)
                  SELECT ?,'payout',?,coalesce(max(seq),0)+1,?,'done',? FROM operations
                  WHERE account=? AND plugin='payout'""",
            (store.account(), code, now, now, store.account()),
        )
        return (
            f"Доступно {value:f} {code}. Достигнут порог {threshold:f} {code}. Перевод выполняется вручную."
        )
    return None


def observe(store, snap, *, baseline=False):
    """Call inside the same transaction that publishes the snapshot and notices."""
    account = store.account()
    now = int(snap.get("observed_at") or time.time())
    old = store.snapshot()[2] if not baseline else {}
    out = []
    with store.tx() as c:
        if not baseline and snap.get("_feed_gap") and not old.get("_feed_gap"):
            out.append(("system", "FunPay сообщил о пропуске в ленте. Сверьте заказы за время перерыва."))
        if not baseline and snap.get("_details_gap") and not old.get("_details_gap"):
            out.append(("system", "Не все детали заказов удалось получить. Проверьте последние продажи."))
        orders = snap.get("_orders")
        facts = snap.get("_facts") or {}
        if isinstance(orders, dict):
            first = baseline or not store.pget("sales_baseline", isinstance(old.get("_orders"), dict))
            first_page = not store.pget(
                "page_baseline", isinstance(old.get("_orders"), dict) and not old.get("_feed_only")
            )
            for oid, state in orders.items():
                if not valid_order(oid):
                    continue
                prev = c.execute(
                    "SELECT * FROM buyers_orders WHERE account=? AND oid=?", (account, oid)
                ).fetchone()
                info = facts.get(oid, {})
                sequence = snap.get("_changes", {}).get(oid, ())
                paid = "active" in sequence
                known_before = prev is not None and prev["state"] != "unknown"
                if known_before and (state == "unknown" or (state == "unpaid" and prev["state"] != "unpaid")):
                    # A malformed or temporarily incomplete page is not a transition.
                    continue
                dispute = info.get("disputed")
                if dispute is True or state == "disputed":
                    state = "disputed"
                    dispute = True
                review = info.get("review")
                previously_unpaid = prev is not None and prev["state"] == "unpaid"
                payment = (
                    not first
                    and state != "unpaid"
                    and (not known_before or previously_unpaid)
                    and (
                        paid or ((prev is None or previously_unpaid) and not first_page and state == "active")
                    )
                )
                fresh = payment and state == "active" and not any(s != "active" for s in sequence)
                if prev is None:
                    c.execute(
                        """INSERT INTO buyers_orders(account,oid,state,first_seen,updated,fresh)
                                 VALUES(?,?,?,?,?,?)""",
                        (account, oid, state, now, now, int(fresh)),
                    )
                elif fresh:
                    c.execute("UPDATE buyers_orders SET fresh=1 WHERE account=? AND oid=?", (account, oid))
                if payment:
                    out.append(("new_order", f"Оплачен заказ #{oid}."))
                if not first and (
                    (prev is not None and prev["state"] != state)
                    or (prev is None and (paid or state in sequence))
                ):
                    if state == "completed":
                        out.append(("closed_order", f"Заказ #{oid} завершён."))
                    elif state == "cancelled":
                        out.append(("cancelled_order", f"Заказ #{oid} отменён."))
                if (
                    not first
                    and (dispute is True or "disputed" in sequence)
                    and (prev is None or prev["disputed"] != 1)
                ):
                    out.append(("dispute", f"Открыт спор по заказу #{oid}."))
                # Missing review is unknown. Only an observed transition permits an automated reply.
                new_review = bool(
                    not first
                    and review
                    and (
                        (prev and prev["review"] == 0)
                        or (prev is None and not first_page and store.pget("reviews_baseline", False))
                        or (
                            prev
                            and prev["review"] is None
                            and prev["state"] == "active"
                            and state == "completed"
                        )
                    )
                )
                if new_review:
                    out.append(("review", f"Заказ #{oid} · оценка {review}/5."))
                c.execute(
                    """UPDATE buyers_orders SET state=?,updated=?,disputed=CASE WHEN ? IS NULL AND disputed=1 THEN 1 ELSE ? END,
                    review=coalesce(?,review),new_review=CASE WHEN ? THEN 0 WHEN ? THEN 1 ELSE new_review END,
                    fresh=CASE WHEN ?='active' THEN fresh ELSE 0 END,
                    buyer=coalesce(buyer,?),lot=coalesce(lot,?),qty=coalesce(qty,?),
                    delivered=coalesce(delivered,?) WHERE account=? AND oid=?""",
                    (
                        state,
                        now,
                        dispute,
                        dispute,
                        review,
                        bool(info.get("replied")),
                        new_review,
                        state,
                        info.get("buyer"),
                        info.get("lot"),
                        info.get("qty"),
                        now if info.get("native_delivery") else None,
                        account,
                        oid,
                    ),
                )
            store.pset("sales_baseline", True)
            if not snap.get("_feed_only"):
                store.pset("page_baseline", True)
            if any("review" in item for item in facts.values()):
                store.pset("reviews_baseline", True)
        for field, kind, label in (
            ("balances", "balance", "Баланс FunPay изменился."),
            ("available_balances", "available", "Доступная к выводу сумма увеличилась."),
        ):
            values = snap.get(field)
            if not isinstance(values, dict) or not values:
                continue
            before = store.pget("last:" + field, old.get(field, {}))
            monitored = (
                (store.pget("payout_threshold") or {}).get("currency")
                if kind == "available" and store.enabled("payout")
                else None
            )
            compared = {code: amount for code, amount in values.items() if code != monitored}
            if not baseline and changed_amounts(before, compared, increasing=kind == "available"):
                out.append((kind, label))
            store.pset("last:" + field, {**before, **values})
        review_count = snap.get("review_count")
        if type(review_count) is int:
            prior = store.pget("last:review_count", old.get("review_count"))
            if (
                not baseline
                and type(prior) is int
                and review_count > prior
                and not any(k == "review" for k, _ in out)
            ):
                out.append(("review", f"Новых отзывов в профиле — {review_count - prior}."))
            store.pset("last:review_count", review_count)
        rating = snap.get("rating")
        if rating is not None and rating != "":
            previous = store.pget("last:rating", old.get("rating"))
            try:
                changed = previous is not None and Decimal(str(previous)) != Decimal(str(rating))
            except InvalidOperation:
                changed = False
            if not baseline and changed:
                out.append(("rating", f"Рейтинг изменился с {previous} до {rating}."))
            store.pset("last:rating", rating)
        if isinstance(snap.get("_chats"), dict):
            previous = store.pget("last:chats", old.get("_chats"))
            count = 0
            for cid, item in snap["_chats"].items():
                last = (previous or {}).get(cid, {})
                if (
                    not baseline
                    and previous is not None
                    and item["unread"]
                    and (not last.get("unread") or last.get("fingerprint") != item.get("fingerprint"))
                ):
                    count += 1
            if count:
                out.append(("message", f"Чатов с новыми непрочитанными сообщениями — {count}."))
            recent = {**(previous or {}), **snap["_chats"]}
            store.pset("last:chats", dict(list(recent.items())[-1000:]))
        if not baseline and (note := _payout(store, c, snap, now)):
            out = [e for e in out if e[0] != "available"]
            out.append(("available", note))
    return out
