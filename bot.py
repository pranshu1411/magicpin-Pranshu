"""Standalone, deterministic offline composer and lazy hosted entry point."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

IST = timezone(timedelta(hours=5, minutes=30))
ALIASES = {
    "category_research_digest_release": "research_digest",
    "research_digest_release": "research_digest",
    "festival": "festival_upcoming",
    "bridal_followup": "wedding_package_followup",
    "scheduled_recurring": "curious_ask_due",
    "external": "local_news_event",
    "appointment_due": "appointment_tomorrow",
    "recall_reminder": "recall_due",
    "slot_open": "unplanned_slot_open",
}
CONSENT = {
    "recall_due": {"recall_reminders"},
    "appointment_tomorrow": {"appointment_reminders"},
    "wedding_package_followup": {"bridal_package_followup", "bridal_followup"},
    "chronic_refill_due": {"refill_reminders"},
    "trial_followup": {"trial_followup", "treatment_followup", "kids_program_updates"},
    "customer_lapsed_soft": {"winback_offers"},
    "customer_lapsed_hard": {"winback_offers"},
    "unplanned_slot_open": {"slot_offers", "appointment_availability"},
    "supply_alert": {"recall_alerts"},
}
CUSTOMER_CATEGORIES = {
    "recall_due": {"dentists"},
    "chronic_refill_due": {"pharmacies"},
    "wedding_package_followup": {"salons"},
    "supply_alert": {"pharmacies"},
}


def obj(value):
    return value if isinstance(value, dict) else {}


def items(value):
    return value if isinstance(value, list) else []


def clean(value):
    """Inline text from a context field, without URLs or placeholder prose."""
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?:https?://|www\.)\S+", "", value, flags=re.I)
    value = " ".join(value.split())
    return value[:420].rstrip() if value not in {"...", "…", "<phone>"} else ""


def human(value):
    return clean(value).replace("_", " ")


def instant(value):
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return date.replace(tzinfo=IST) if date.tzinfo is None else date


def label(value, *, timed=False):
    date = instant(value)
    if not date:
        return ""
    date = date.astimezone(IST)
    day = f"{date.day} {date:%b}"
    if not timed:
        return day
    return f"{date:%a} {day}, {date:%I:%M %p}".replace(", 0", ", ")


def amount(value):
    return (f"{value:,.12g}" if isinstance(value, (int, float)) and not isinstance(value, bool)
            and isfinite(value) else "")


def period(value):
    return {"7d": "over 7 days", "30d": "over 30 days", "24h": "over 24 hours",
            "week": "this week"}.get(clean(value), "")


def percent(value):
    return f"{abs(value) * 100:.2f}".rstrip("0").rstrip(".") + "%" if amount(value) else ""


def trigger_kind(trigger):
    kind = clean(trigger.get("kind"))
    return ALIASES.get(kind, kind)


def trigger_link(trigger, field):
    payload = obj(trigger.get("payload"))
    direct, nested = trigger.get(field), payload.get(field)
    if direct and nested and direct != nested:
        raise ValueError(f"Conflicting {field}")
    if field == "customer_id" and payload.get("patient_id"):
        if (direct or nested) and payload["patient_id"] != (direct or nested):
            raise ValueError("Conflicting customer_id")
        return direct or nested or payload["patient_id"]
    return direct or nested


def sender(trigger):
    return "merchant_on_behalf" if trigger.get("scope") == "customer" else "vera"


def suppression_note(category, merchant, trigger, customer, now=None):
    """Return the reason a tuple must not be used for outreach."""
    if trigger.get("scope") not in ("merchant", "customer"):
        return "Missing or invalid recipient scope."
    if category.get("slug") and merchant.get("category_slug") and category["slug"] != merchant["category_slug"]:
        return "Category and merchant do not match."
    payload = obj(trigger.get("payload"))
    if payload.get("category") and payload["category"] != category.get("slug"):
        return "Trigger category does not match the merchant."
    try:
        merchant_id = trigger_link(trigger, "merchant_id")
        customer_id = trigger_link(trigger, "customer_id")
    except ValueError as error:
        return str(error)
    if merchant_id and merchant_id != merchant.get("merchant_id"):
        return "Trigger belongs to another merchant."
    expiry = instant(trigger.get("expires_at"))
    if now and expiry and expiry <= now:
        return "Trigger has expired."
    if sender(trigger) == "vera":
        return "Merchant trigger contains a customer recipient." if customer_id else ""
    if not customer or customer.get("merchant_id") != merchant.get("merchant_id"):
        return "Customer ownership could not be verified."
    if customer_id and customer_id != customer.get("customer_id"):
        return "Trigger belongs to another customer."
    kind = trigger_kind(trigger)
    if kind in CUSTOMER_CATEGORIES and category.get("slug") not in CUSTOMER_CATEGORIES[kind]:
        return "Customer trigger is incompatible with the merchant category."
    consent = obj(customer.get("consent"))
    preferences = obj(customer.get("preferences"))
    opted_at = instant(consent.get("opted_in_at"))
    if (not opted_at or (now and opted_at > now) or consent.get("opted_out_at")
            or preferences.get("reminder_opt_in") is False
            or preferences.get("channel") not in (None, "whatsapp", "whatsapp_via_parent", "whatsapp_via_son")
            or not CONSENT.get(kind, set()).intersection(x for x in items(consent.get("scope")) if isinstance(x, str))):
        return "No matching active consent for this outreach."
    return ""


def digest_item(category, payload, allowed=()):
    digest = [obj(item) for item in items(category.get("digest"))]
    ref = next((payload.get(key) for key in ("top_item_id", "digest_item_id", "alert_id", "digest_id")
                if payload.get(key)), None)
    inline = obj(payload.get("top_item"))
    ref = ref or inline.get("id")
    if ref:
        return next((item for item in digest if item.get("id") == ref), inline if inline.get("id") == ref else {})
    if inline:
        return inline
    if clean(payload.get("title")) and clean(payload.get("source")):
        return payload
    return next((item for item in digest if item.get("kind") in allowed and clean(item.get("source"))), {})


def greeting(category, merchant, customer, use_customer):
    identity = obj(merchant.get("identity"))
    business = clean(identity.get("name")) or "the team"
    if use_customer:
        customer_identity = obj(customer.get("identity"))
        pref = clean(customer_identity.get("language_pref")).lower()
        name = clean(customer_identity.get("name"))
        parent = re.search(r"\(parent:\s*([^)]*)\)", name, flags=re.I)
        name = parent.group(1) if parent else name
        channel = obj(customer.get("preferences")).get("channel")
        if channel == "whatsapp_via_son" or name.startswith("("):
            name = ""
        hello = "Namaste" if pref in {"hi", "hindi", "hi-en mix"} else "Hi"
        return f"{hello}{' ' + name if name else ''}, {business} here.", pref
    owner = clean(identity.get("owner_first_name"))
    if owner and category.get("slug") == "dentists" and not owner.lower().startswith(("dr.", "dr ")):
        owner = "Dr. " + owner
    languages = items(identity.get("languages"))
    mixed = "hi" in languages and "en" in languages
    prefer_hi = "hi" in languages and "en" not in languages
    voice = obj(category.get("voice"))
    use_hi = prefer_hi or (mixed and voice.get("code_mix") == "hindi_english_natural"
                           and category.get("slug") != "dentists")
    return f"{'Namaste' if use_hi else 'Hi'} {owner or business},", "hi-en mix" if use_hi else "en"


@dataclass(frozen=True)
class Plan:
    greeting: str
    fact: str
    ask: str
    cta: str
    rationale: str
    intent: str = ""
    detail: str = ""
    language: str = "en"
    slots: tuple[str, ...] = ()

    @property
    def body(self):
        return " ".join(part for part in (self.greeting, self.fact, self.ask) if part)


def slot_list(payload, now):
    slots = items(payload.get("available_slots")) or items(payload.get("next_session_options"))
    results = []
    for slot in slots:
        value = obj(slot).get("iso") if isinstance(slot, dict) else slot
        time = instant(value)
        if time and (not now or time > now):
            results.append((time, label(value, timed=True)))
    return [text for _, text in sorted(set(results))][:2]


def customer_content(kind, payload, customer, now):
    relationship = obj(customer.get("relationship"))
    last = instant(payload.get("last_service_date") or relationship.get("last_visit"))
    slots = slot_list(payload, now)
    if kind == "recall_due":
        due = instant(payload.get("due_date"))
        if not due or (now and ((last and last > now) or due - now > timedelta(days=30))):
            return None
        fact = f"Your cleaning recall is due {label(payload['due_date'])}."
        if slots:
            fact += f" We have {' or '.join(slots)} available."
            cta = "multi_choice_slot" if len(slots) > 1 else "binary_yes_no"
            ask = "Reply 1 for the first time or 2 for the second." if len(slots) > 1 else "Would that time work for you?"
            return fact, ask, cta, "booking", "cleaning recall"
        return fact, "Would you like us to check appointment times?", "binary_yes_no", "booking", "cleaning recall"
    if kind == "appointment_tomorrow":
        time_value = next((payload.get(key) for key in ("appointment_at", "appointment_time_iso", "scheduled_at",
                                                        "appointment_iso", "starts_at") if payload.get(key)), None)
        time = instant(time_value)
        if not time or (now and (time <= now or (time.astimezone(IST).date() - now.astimezone(IST).date()).days != 1)):
            return None
        return f"A quick reminder about your appointment on {label(time_value, timed=True)}.", (
            "Can you confirm you'll be there?"), "binary_confirm_cancel", "appointment", "appointment"
    if kind == "wedding_package_followup":
        wedding = payload.get("wedding_date") or obj(customer.get("preferences")).get("wedding_date")
        if not instant(wedding) or (now and instant(wedding) <= now):
            return None
        trial = label(payload.get("trial_completed"))
        opening = f"Following up on your bridal trial on {trial}." if trial else "A quick bridal follow-up."
        return (f"{opening} With your wedding on {label(wedding)}, we can talk through skin prep and timing.",
                "Would you like to go over the options?", "binary_yes_no", "booking", "bridal prep")
    if kind == "chronic_refill_due":
        due = payload.get("stock_runs_out_iso") or payload.get("due_date")
        if not instant(due) or (now and instant(due) <= now):
            return None
        name = clean(obj(customer.get("identity")).get("name"))
        via_son = obj(customer.get("preferences")).get("channel") == "whatsapp_via_son"
        subject = f"{name}'s" if via_son and name else "your"
        return (f"A quick reminder that {subject} scheduled refill is due around {label(due)}.",
                "Shall we check availability for your refill?", "binary_yes_no", "booking", "refill availability")
    if kind in {"customer_lapsed_hard", "customer_lapsed_soft"}:
        if customer.get("state") not in {"lapsed_soft", "lapsed_hard", "churned"}:
            return None
        days = amount(payload.get("days_since_last_visit"))
        if not days and now and last and last < now:
            days = amount((now - last).days)
        if not days and not last:
            return None
        fact = (f"It's been about {days} days since your last visit." if days
                else f"You last visited us on {label(relationship.get('last_visit'))}.")
        return fact, "Would you like us to check times for a return visit?", "binary_yes_no", "booking", "return visit"
    if kind == "trial_followup":
        trial = label(payload.get("trial_date"))
        if not trial:
            return None
        fact = f"Thanks for joining the trial on {trial}."
        if slots:
            fact += f" The next option is {slots[0]}."
        return fact, "Would you like to come to the next session?", "binary_yes_no", "booking", "next trial session"
    if kind == "unplanned_slot_open" and slots:
        return f"A time has opened on {slots[0]}.", "Would that work for you?", "binary_yes_no", "booking", "open slot"
    if kind == "supply_alert":
        batches = ", ".join(filter(None, map(clean, items(payload.get("affected_batches")))))
        if batches and clean(payload.get("molecule")):
            return (f"A recall covers {clean(payload['molecule'])} batches {batches}. We can help check the batch on your pack.",
                    "Would you like us to check it with you?", "binary_yes_no", "booking", "batch check")
    return None


def knowledge(kind, category, merchant, payload):
    allowed = {"research_digest": ("research",), "regulation_change": ("compliance",),
               "cde_opportunity": ("cde",), "supply_alert": ("alert",),
               "category_trend_movement": ("trend",), "category_seasonal": ("seasonal",)}
    item = digest_item(category, payload, allowed[kind])
    title, source = clean(item.get("title")), clean(item.get("source"))
    if kind == "supply_alert":
        batches = ", ".join(filter(None, map(clean, items(payload.get("affected_batches")))))
        drug = clean(payload.get("molecule"))
        if batches and drug:
            manufacturer = clean(payload.get("manufacturer"))
            fact = f"Recall notice: {drug} batches {batches}" + (f" from {manufacturer}." if manufacturer else ".")
            if source:
                fact += f" Source: {source}."
            return (fact + " Start by checking those batch numbers in stock and dispensing records.",
                    "Want a batch-check and replacement checklist?", "binary_yes_no", "checklist",
                    f"Recall check for {drug} batches {batches}.")
    if kind == "category_trend_movement":
        query = clean(payload.get("query"))
        delta = payload.get("delta_yoy")
        if query and percent(delta):
            source = clean(payload.get("source")) or source
            where = clean(payload.get("locality") or payload.get("city"))
            direction = "up" if delta > 0 else "down" if delta < 0 else "unchanged"
            change = f"{direction} {percent(delta)}" if delta else direction
            fact = f'Searches for "{query}" are {change} year over year'
            fact += f" in {where}." if where else "."
            fact += f" Source: {source}." if source else ""
            return fact, "Want a listing draft for that query?", "binary_yes_no", "draft", f"Listing draft for {query}."
    if not title or not source:
        return None
    if kind == "research_digest":
        summary = clean(item.get("summary"))
        n = amount(item.get("trial_n"))
        cohort = amount(obj(merchant.get("customer_aggregate")).get("high_risk_adult_count"))
        fact = f"From {source}: {title.rstrip('.')}."
        if summary:
            fact += f" {summary.split('. ', 1)[0].rstrip('.')}."
        if n:
            fact += f" Trial size: {n}."
        if cohort and item.get("patient_segment") in {"high_risk_adults", "high-risk adults"}:
            fact += f" Relevant to the {cohort} high-risk adults on your roster."
        detail = summary or title
        return fact, "Want the key findings in a short brief?", "binary_yes_no", "summary", f"{detail.rstrip('.')}. Source: {source}."
    if kind == "cde_opportunity":
        date = label(item.get("date"), timed="T" in clean(item.get("date")))
        credits = amount(payload.get("credits", item.get("credits")))
        fact = f"{title.rstrip('.')} ({source})"
        fact += f" is on {date}." if date else "."
        if credits:
            fact += f" It carries {credits} CDE credits."
        return fact, "Want the session details?", "binary_yes_no", "summary", clean(item.get("summary")) or fact
    fact = f"{source}: {title.rstrip('.')}."
    if kind == "regulation_change":
        deadline = label(payload.get("deadline_iso"))
        if deadline and deadline not in fact and clean(payload.get("deadline_iso")) not in fact:
            fact += f" Effective {deadline}."
        return fact, "Want a checklist to review against the notice?", "binary_yes_no", "checklist", (
            clean(item.get("actionable")) or fact)
    return fact, "Want a short action list for your business?", "binary_yes_no", "checklist", (
        clean(item.get("actionable")) or clean(item.get("summary")) or fact)


def performance(kind, category, merchant, payload):
    snapshot = obj(merchant.get("performance"))
    deltas = obj(snapshot.get("delta_7d"))
    metric = clean(payload.get("metric"))
    direction = -1 if kind in {"perf_dip", "seasonal_perf_dip"} else 1
    delta = payload.get("delta_pct")
    window = period(payload.get("window"))
    if not metric or not amount(delta):
        for candidate in ("calls", "views", "directions", "leads", "ctr"):
            current = deltas.get(f"{candidate}_pct")
            if amount(current) and current * direction > 0:
                metric, delta, window = candidate, current, "over 7 days"
                break
    if not metric or not amount(delta) or delta * direction <= 0:
        return None
    metric_name = {"ctr": "click-through rate", "views": "profile views"}.get(metric, human(metric))
    fact = f"Your {metric_name} {'rose' if delta > 0 else 'fell'} {percent(delta)}"
    fact += f" {window}." if window else "."
    locality = clean(obj(merchant.get("identity")).get("locality"))
    if kind == "seasonal_perf_dip" and payload.get("is_expected_seasonal") is True:
        members = amount(obj(merchant.get("customer_aggregate")).get("total_active_members"))
        fact += " Your data flags this as a seasonal dip."
        if members:
            fact += f" The {members} active members are a practical retention starting point."
        return fact, "Want an attendance challenge draft?", "binary_yes_no", "draft", "A return-to-class attendance challenge"
    metric_value = snapshot.get(metric)
    days = amount(snapshot.get("window_days"))
    count = percent(metric_value) if metric == "ctr" else amount(metric_value)
    if count and days:
        fact += f" The {days}-day snapshot shows {count} {metric_name}." if metric != "ctr" else (
            f" Your {days}-day click-through rate is {count}.")
    if locality:
        detail = f"{metric_name.capitalize()} for your {locality} listing"
    else:
        detail = f"{metric_name.capitalize()} for your listing"
    if delta > 0:
        return fact, "Want a quick listing check to see what might be worth repeating?", "binary_yes_no", "audit", detail
    return fact, "Want a short checklist to find where customers might be dropping off?", "binary_yes_no", "audit", detail


def active_offer(merchant, keyword="", *, audiences=None):
    return next((clean(offer.get("title")) for offer in map(obj, items(merchant.get("offers")))
                 if offer.get("status") == "active" and clean(offer.get("title"))
                 and (audiences is None or offer.get("audience") in audiences)
                 and keyword in clean(offer.get("title")).lower()), "")


def merchant_check_in(kind, category, merchant, payload):
    """When an event is incomplete, anchor the next step in a current merchant fact."""
    identity = obj(merchant.get("identity"))
    locality = clean(identity.get("locality"))
    listing = f"your {locality} listing" if locality else "your listing"
    snapshot = obj(merchant.get("performance"))
    calls, window = amount(snapshot.get("calls")), amount(snapshot.get("window_days"))
    if kind == "competitor_opened":
        offer = active_offer(merchant)
        if offer and locality:
            return (f"For {listing}, {offer} is a concrete reason for customers to choose you if nearby options change.",
                    "Want a listing draft that brings that offer forward?", "binary_yes_no", "draft",
                    f"A listing draft for {offer}.")
    if kind == "festival_upcoming" and payload.get("placeholder") is True:
        season = next((obj(beat) for beat in items(category.get("seasonal_beats"))
                       if "festival" in clean(obj(beat).get("note")).casefold()), {})
        months = clean(season.get("month_range"))
        if months and locality:
            return (f"{months} is flagged as a festival window for your category. We can prep an update for {listing} early.",
                    "Want a festival timetable post draft?", "binary_yes_no", "draft", "A festival timetable post")
    if kind == "perf_dip" and payload.get("placeholder") is True:
        views = obj(snapshot.get("delta_7d")).get("views_pct")
        if amount(views) and views > 0:
            return (f"Profile views for {listing} are up {percent(views)} over 7 days. "
                    "I'd check which metric fell before making changes.",
                    "Want a quick checklist for verifying the dip?", "binary_yes_no", "audit", "The reported performance dip")
    if kind == "dormant_with_vera" and calls and window:
        return (f"Quick check-in on {listing}: it recorded {calls} calls over {window} days.",
                "What's the one customer enquiry you'd like your listing to answer better?",
                "open_ended", "curiosity", "customer enquiries")
    if kind == "milestone_reached" and calls and window:
        return (f"{listing[0].upper() + listing[1:]} drew {calls} calls over {window} days.",
                "What milestone are you working towards next?", "open_ended", "curiosity", "milestone")
    return None


def event(kind, category, payload):
    if kind == "ipl_match_today":
        match = clean(payload.get("match"))
        if not match:
            return None
        venue, time = clean(payload.get("venue")), label(payload.get("match_time_iso"), timed=True)
        fact = match + (f" at {venue}" if venue else "") + (f" on {time}" if time else "") + "."
        if payload.get("is_weeknight") is False and category.get("slug") == "restaurants":
            fact += " For a weekend match, I'd draft the offer around delivery and keep your current offer terms."
            ask, detail = "Want a match-day delivery post draft?", "A match-day delivery post"
        else:
            ask, detail = "Want a match-day post draft?", "A match-day post"
        return fact, ask, "binary_yes_no", "draft", detail
    if kind == "festival_upcoming":
        festival = clean(payload.get("festival"))
        if not festival:
            return None
        when = label(payload.get("date") or payload.get("date_iso"))
        days = payload.get("days_until")
        fact = f"{festival} is on {when}." if when else f"{festival} is on the calendar."
        relevance = items(payload.get("category_relevance"))
        if relevance and category.get("slug") not in relevance:
            return None
        early = amount(days) and days > 30
        ask = ("Want an outline you can save for festival planning?" if early
               else f"Want a short {festival} post draft?")
        return fact, ask, "binary_yes_no", "draft", f"A {festival} campaign"
    if kind == "weather_heatwave":
        city = clean(payload.get("city") or payload.get("locality"))
        temp = amount(payload.get("temperature_c", payload.get("temp_c")))
        if not temp and not city and not clean(payload.get("headline")):
            return None
        fact = clean(payload.get("headline")) or ("A heatwave is flagged" + (f" for {city}" if city else "")
                                                 + (f" with temperatures of {temp}°C" if temp else ""))
        return (fact.rstrip(".") + ".", "Want a customer update draft about visits or pickup?",
                "binary_yes_no", "draft", "A heatwave customer update")
    if kind == "local_news_event":
        headline = clean(payload.get("headline") or payload.get("title") or payload.get("event"))
        if headline:
            source = clean(payload.get("source"))
            fact = headline.rstrip(".") + (f" ({source})." if source else ".")
            return fact, "Want a short customer notice about the change?", "binary_yes_no", "draft", headline
    if kind == "competitor_opened":
        name = clean(payload.get("competitor_name"))
        distance = amount(payload.get("distance_km"))
        if name:
            fact = f"{name} opened" + (f" {distance} km away" if distance else " nearby") + "."
            return (fact, "Want a listing comparison focused on how your services stand out?",
                    "binary_yes_no", "audit", "A side-by-side listing review")
    return None


def merchant_content(kind, category, merchant, payload):
    if kind in {"research_digest", "regulation_change", "cde_opportunity", "supply_alert",
                "category_trend_movement", "category_seasonal"}:
        return knowledge(kind, category, merchant, payload)
    if kind in {"perf_dip", "perf_spike", "seasonal_perf_dip"}:
        return performance(kind, category, merchant, payload) or merchant_check_in(kind, category, merchant, payload)
    if kind in {"ipl_match_today", "festival_upcoming", "weather_heatwave", "local_news_event", "competitor_opened"}:
        return event(kind, category, payload) or merchant_check_in(kind, category, merchant, payload)

    identity = obj(merchant.get("identity"))
    subscription = obj(merchant.get("subscription"))
    locality = clean(identity.get("locality"))
    place = f" in {locality}" if locality else ""
    if kind == "active_planning_intent":
        topic = human(payload.get("intent_topic"))
        if not topic:
            return None
        if "thali" in topic:
            thali = active_offer(merchant, "thali")
            basis = f"Use your {thali} as the starting point." if thali else "Use your existing lunch menu as the starting point."
            fact = (f"Here's a first pass for office thali orders{place}. {basis} "
                    "Set a minimum headcount, a pre-order cutoff and a delivery window. "
                    "Price the bulk tier after checking packaging and delivery costs.")
            detail = "Office thali enquiry: share your headcount, lunch date and office address so we can quote a bundle."
        elif "kids yoga" in topic:
            fact = ("Here's a starter plan for the kids' yoga camp: open with an instructor-led trial, "
                    "group children by age, and ask parents which time works before setting the schedule.")
            detail = "Kids' yoga trial: parents can message us with their child's age and preferred time for the next session."
        else:
            fact = (f"For the {topic} you asked about, start with one pilot. Define who it's for, "
                    "what's included and how customers enquire before locking in a price or schedule.")
            detail = f"A first-pass enquiry post for {topic}"
        return fact, "Want a WhatsApp draft for the first enquiries?", "binary_yes_no", "draft", detail
    if kind == "curious_ask_due":
        offer = active_offer(merchant)
        category_hint = {"salons": "service", "restaurants": "dish", "dentists": "treatment",
                         "gyms": "class", "pharmacies": "product"}.get(category.get("slug"), "service")
        fact = (f"I can turn one customer question about {offer} into a reply you can reuse." if offer
                else f"I can turn a customer question from this week{place} into a WhatsApp reply you can reuse.")
        return fact, f"Which {category_hint} have people asked about most this week?", "open_ended", "curiosity", category_hint
    if kind in {"renewal_due", "winback_eligible"}:
        plan = clean(subscription.get("plan") or payload.get("plan"))
        name = f"Your {plan} plan" if plan else "Your subscription"
        if kind == "renewal_due":
            days = subscription.get("days_remaining", payload.get("days_remaining"))
            if not amount(days) or days < 0 or subscription.get("status") == "expired":
                return None
            fact = f"{name} expires in {amount(days)} days." if days else f"{name} is due for renewal."
            price = amount(payload.get("renewal_amount"))
            if price:
                fact += f" Your renewal quote is ₹{price}."
            return fact, "Want the renewal steps here?", "binary_yes_no", "renewal", fact
        days = amount(subscription.get("days_since_expiry", payload.get("days_since_expiry")))
        if not days or subscription.get("status") in {"active", "trial"}:
            return None
        return (f"{name} ended {days} days ago.", "Want a quick review of your listing before deciding whether to restart?",
                "binary_yes_no", "audit", "A listing review before restarting")
    if kind == "gbp_unverified" and (identity.get("verified") is False
                                    or ("verified" not in identity and payload.get("verified") is False)):
        return (f"Your Google listing{place} is still unverified.", "Want the verification steps for your listing?",
                "binary_yes_no", "verification", human(payload.get("verification_path")))
    if kind == "review_theme_emerged":
        theme, count = human(payload.get("theme")), amount(payload.get("occurrences_30d"))
        if not theme:
            review = next((obj(row) for row in items(merchant.get("review_themes"))
                           if obj(row).get("sentiment") == "neg" and obj(row).get("theme")), {})
            theme, count = human(review.get("theme")), amount(review.get("occurrences_30d"))
        if theme and count:
            return f"{count} reviews in the past 30 days mention {theme}.", (
                "Want a customer reply draft that addresses it?"), "binary_yes_no", "draft", f"A reply about {theme}"
    if kind == "milestone_reached":
        metric = human(payload.get("metric"))
        current, milestone = payload.get("value_now"), payload.get("milestone_value")
        if metric and amount(current) and amount(milestone):
            fact = (f"You're at {amount(current)} for {metric}, just {amount(milestone - current)} short of {amount(milestone)}."
                    if current < milestone else f"You've reached {amount(current)} for {metric}, past the {amount(milestone)} mark.")
            if current == milestone:
                fact = f"You've reached {amount(milestone)} for {metric}."
            ask = ("Want a review request draft for recent customers?" if current < milestone
                   else "Want a thank-you post draft?")
            return fact, ask, "binary_yes_no", "draft", "A customer message about your milestone"
    if kind == "dormant_with_vera":
        topic = human(payload.get("last_topic"))
        days = amount(payload.get("days_since_last_merchant_message"))
        if topic and days:
            return f"It's been {days} days since we last spoke about {topic}.", (
                "Is there anything on your Google listing you'd like me to help with this week?"), "open_ended", "curiosity", "listing"
    headline = clean(payload.get("headline") or payload.get("title"))
    source = clean(payload.get("source"))
    if kind and headline and source and not payload.get("placeholder"):
        return (f"{source}: {headline.rstrip('.')}.", "Want a quick summary of what this could mean for your business?",
                "binary_yes_no", "summary", headline)
    return merchant_check_in(kind, category, merchant, payload)


def make_plan(category, merchant, trigger, customer=None, now=None):
    blocked = suppression_note(category, merchant, trigger, customer, now)
    if blocked:
        return None, blocked
    kind = trigger_kind(trigger)
    payload = obj(trigger.get("payload"))
    customer_scope = sender(trigger) == "merchant_on_behalf"
    if customer_scope:
        content = customer_content(kind, payload, customer, now)
    else:
        location = obj(merchant.get("identity"))
        if kind in {"weather_heatwave", "local_news_event", "ipl_match_today"} and payload.get("city") and location.get("city"):
            if clean(payload["city"]).casefold() != clean(location["city"]).casefold():
                return None, "Event city does not match the merchant."
        if now and kind == "ipl_match_today":
            kickoff = instant(payload.get("match_time_iso"))
            if kickoff and kickoff <= now:
                return None, "Match has already started."
        content = merchant_content(kind, category, merchant, payload)
    if not content:
        return None, "Insufficient applicable facts for this trigger."
    greeting_text, language = greeting(category, merchant, customer, customer_scope)
    fact, ask, cta, intent, detail = content
    if language in {"hi", "hindi", "hi-en mix"} and cta == "binary_yes_no":
        if customer_scope:
            asks = {
                "refill availability": "Refill ki availability check karein?",
                "cleaning recall": "Appointment ke timings check karein?",
                "return visit": "Agli visit ke liye timings check karein?",
            }
            if not slot_list(payload, now):
                ask = asks.get(detail, ask)
        elif ask.startswith("Want ") and intent == "draft":
            subject = ask[5:-1]
            ask = f"{subject[0].upper() + subject[1:]} bana du?"
    if customer_scope and kind == "recall_due":
        cleaning = active_offer(merchant, "cleaning", audiences=(None, "all", "repeat_user", "existing_customer"))
        if cleaning:
            fact = f"{fact} Current offer: {cleaning}."
        if cta == "multi_choice_slot" and language in {"hi", "hindi", "hi-en mix"}:
            ask = "Pehla time chahiye toh 1 reply karein, doosre ke liye 2."
    voice = obj(category.get("voice"))
    body = " ".join((greeting_text, fact, ask)).casefold()
    taboos = items(voice.get("vocab_taboo")) + items(voice.get("taboos"))
    for taboo in taboos:
        term = clean(taboo).split(" (", 1)[0].casefold()
        if term and re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", body):
            return None, "Selected wording conflicts with category voice constraints."
    if payload.get("placeholder"):
        rationale = (f"{human(kind).capitalize()} has no event details. "
                     "Uses applicable current context and leaves unverified event specifics open.")
    else:
        rationale = (f"{human(kind).capitalize()} uses the supplied event and recipient context "
                     f"to offer {human(intent) or 'a relevant next step'}.")
    if customer_scope:
        rationale += " Customer ownership and outreach consent matched."
    slots = tuple(slot_list(payload, now)) if customer_scope and intent == "booking" else ()
    if kind != "recall_due":
        slots = slots[:1]
    return Plan(greeting_text, fact, ask, cta, rationale, intent, detail, language, slots), ""


def compose(category: dict, merchant: dict, trigger: dict, customer: dict | None = None) -> dict:
    """Compose deterministically. An empty body with CTA none means suppress."""
    plan, reason = make_plan(category, merchant, trigger, customer)
    return {
        "body": plan.body if plan else "",
        "cta": plan.cta if plan else "none",
        "send_as": sender(trigger),
        "suppression_key": trigger.get("suppression_key") or trigger.get("id") or "",
        "rationale": plan.rationale if plan else f"Suppressed. {reason}",
    }


def __getattr__(name):
    if name == "app":
        from vera.api import app
        return app
    raise AttributeError(name)
