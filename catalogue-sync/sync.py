"""Build the On sort ? catalogue from configured OpenAgenda public agendas."""
import argparse
from collections import Counter
import datetime as dt
import json
import os
import re
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
COMMUNES = {
    ("lieusaint", "77127"): "Lieusaint",
    ("moissy-cramayel", "77550"): "Moissy-Cramayel",
    ("savigny-le-temple", "77176"): "Savigny-le-Temple",
    ("cesson", "77240"): "Cesson",
}
CATEGORIES = {
    "cinema": {"cinéma", "ciné-débat", "projection"},
    "spectacles": {"spectacle", "théâtre", "danse", "opéra", "cabaret", "kabarett", "marionnettes"},
    "musique": {"musique", "concert"},
    "expositions_arts_visuels": {"exposition", "peinture", "photographie"},
    "livres_rencontres": {"lecture", "littérature", "livre"},
    "ateliers_animations": {"atelier", "médiathèque", "ludothèque"},
}
STATUS = {1: "announced", 2: "announced", 3: "unavailable",
          4: "postponed", 5: "sold_out", 6: "cancelled"}
MAX_BYTES = 5_000_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_json(url, headers=None):
    if not web_url(url) or urlsplit(url).scheme != "https":
        raise ValueError("Une URL HTTPS est nécessaire.")
    request = Request(url, headers={"Accept": "application/json", **(headers or {})})
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise ValueError("La réponse dépasse la taille maximale.")
    return json.loads(payload)


def web_url(value):
    if not isinstance(value, str):
        return None
    parts = urlsplit(value)
    return value if parts.scheme in {"http", "https"} and parts.hostname and not parts.username else None


def translated(value):
    if isinstance(value, dict):
        value = value.get("fr")
    return value.strip() if isinstance(value, str) else ""


def named_party(value):
    if isinstance(value, dict):
        return translated(value.get("name") or value.get("title"))
    return translated(value)


def parse_date(value):
    date = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("Un horaire OpenAgenda doit préciser son fuseau.")
    return date


class OpenAgendaAdapter:
    def __init__(self, source):
        self.uid = int(source["uid"])
        self.slug = source["slug"]
        self.category = source.get("category")
        if self.category is not None and self.category not in CATEGORIES:
            raise ValueError("Catégorie de source inconnue.")

    def fetch(self, key):
        if not key.startswith("oa_pk_"):
            raise ValueError("Configurer une clé publique OpenAgenda oa_pk_ dans OPENAGENDA_KEY.")
        events = []
        seen = set()
        offset = 0
        while True:
            query = urlencode([("size", 100), ("from", offset), ("sort", "timings.asc"),
                               ("relative[]", "current"), ("relative[]", "upcoming"),
                               ("includeLabels", 1), ("detailed", 1),
                               ("geo[northEast][lat]", 48.71), ("geo[northEast][lng]", 2.67),
                               ("geo[southWest][lat]", 48.52), ("geo[southWest][lng]", 2.44)])
            url = f"https://api.openagenda.com/v2/agendas/{self.uid}/events?{query}"
            data = read_json(url, {"key": key})
            page = data["events"]
            total = data["total"]
            if not isinstance(page, list) or type(total) is not int or total < 0:
                raise ValueError("Format de pagination OpenAgenda inattendu.")
            for record in page:
                uid = record["uid"]
                if uid in seen:
                    raise ValueError("La pagination a changé pendant la collecte. Relancer l’import.")
                seen.add(uid)
                events.append(record)
            offset += len(page)
            if offset == total:
                return events
            if not page or offset > total or offset >= 10_000:
                raise ValueError("Collecte OpenAgenda incomplète. Choisir un agenda plus ciblé.")

    def occurrences(self, record, now, report):
        location = record.get("location") or {}
        town = translated(location.get("city")).casefold()
        commune = COMMUNES.get((town, str(location.get("postalCode", ""))))
        if not commune:
            return []
        report["local_records"] += 1
        rights = record.get("rights") or {}
        license = rights.get("license") or {}
        licensor = named_party(rights.get("licensor"))
        updated_at = translated(record.get("updatedAt"))
        if license.get("id") != "etalab-2.0" or not licensor or not updated_at:
            report["unverified_rights"] += 1
            return []

        title = translated(record.get("title"))
        summary = translated(record.get("description"))
        keywords = record.get("keywords") or {}
        if isinstance(keywords, dict):
            keywords = keywords.get("fr") or []
        if not isinstance(keywords, list):
            keywords = []
        labels = {word.strip().casefold() for word in keywords if isinstance(word, str)}
        extra = record.get("categorie")
        if isinstance(extra, dict):
            labels.add(translated(extra.get("label")).casefold())
        terms = set(re.findall(r"[^\W\d_]+", f"{title} {summary}".casefold()))
        category = self.category or next((name for name, known in CATEGORIES.items() if labels & known), None)
        if not category:
            category = next((name for name, known in CATEGORIES.items() if terms & known), None)
        if not category:
            report["unmapped_category"] += 1
            return []

        record_id = int(record["uid"])
        slug = translated(record.get("slug"))
        timings = record.get("timings") or []
        status_code = record.get("status", 1)
        if isinstance(status_code, dict):
            status_code = status_code.get("value", status_code.get("id"))
        status = STATUS.get(status_code) if isinstance(status_code, int) else None
        if not title or not slug or not status or not timings:
            report["incomplete_records"] += 1
            return []
        source_url = (web_url(record.get("canonicalUrl"))
                      or f"https://openagenda.com/fr/{quote(self.slug, safe='')}/events/{quote(slug, safe='')}")
        origin = record.get("originAgenda") or {}
        identity = int(origin.get("uid") or (rights.get("licensor") or {}).get("agendaUid") or self.uid)
        group_id = f"openagenda-{identity}-{record_id}"
        conditions = translated(record.get("conditions"))
        free = conditions.casefold().rstrip(".") in {"gratuit", "entrée libre", "accès libre", "gratuit pour tous"}
        registration = record.get("registration") or []
        if not isinstance(registration, list):
            registration = []
        booking = next((web_url(item.get("value")) for item in registration
                        if isinstance(item, dict) and item.get("type") == "link" and web_url(item.get("value"))), None)
        out = []
        for timing in timings:
            start = parse_date(timing["begin"])
            end = parse_date(timing["end"])
            if end < start:
                raise ValueError("Un horaire OpenAgenda se termine avant son début.")
            if end <= now:
                continue
            if timing.get("uid") is not None:
                suffix = str(timing["uid"])
            else:
                suffix = start.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") if len(timings) > 1 else "single"
            out.append({
                "id": f"{group_id}-{suffix}", "groupId": group_id,
                "title": title, "category": category, "commune": commune,
                "venue": translated(location.get("name")) or commune,
                "address": translated(location.get("address")) or commune,
                "startsAt": start.astimezone(PARIS).isoformat(timespec="seconds"),
                "endsAt": end.astimezone(PARIS).isoformat(timespec="seconds"),
                "timePrecision": "dateTime", "openingHoursNote": None,
                "summary": summary or title, "access": conditions or "Consulter la source.",
                "contactPhone": None, "status": status, "sourceUrl": source_url,
                "bookingUrl": booking, "lastVerifiedAt": now.isoformat(timespec="seconds"),
                "attribution": f"{licensor} · Licence Ouverte 2.0 · OpenAgenda · Source mise à jour le {parse_date(updated_at).date().isoformat()}",
                "price": {"publicFilterCents": 0 if free else None,
                          "displayLabel": "Gratuit" if free else "Prix non renseigné",
                          "conditions": conditions or None},
                "visual": {"fallbackKey": category, "status": "no_asset_identified"},
            })
        return out


def snapshot(sources, now, key):
    events = {}
    seen_slots = set()
    for source in sources:
        adapter = OpenAgendaAdapter(source)
        report = Counter()
        for record in adapter.fetch(key):
            for event in adapter.occurrences(record, now, report):
                slot = (event["sourceUrl"], event["commune"], event["startsAt"])
                if event["id"] in events or slot in seen_slots:
                    continue
                events[event["id"]] = event
                seen_slots.add(slot)
                report[event["commune"]] += 1
        print(f"Agenda {adapter.uid}: {dict(report)}")
    return {"schemaVersion": 1, "kind": "catalog", "timeZone": "Europe/Paris",
            "snapshotDate": now.date().isoformat(),
            "events": sorted(events.values(), key=lambda event: (event["startsAt"], event["id"]))}


def future_count(data, now):
    if data["schemaVersion"] != 1 or data["kind"] != "catalog" or data["timeZone"] != "Europe/Paris":
        raise ValueError("Catalogue précédent incompatible.")
    return sum(event["status"] == "announced" and parse_date(event["endsAt"]) > now for event in data["events"])


def validate_volume(data, previous, now, allow_empty):
    current = future_count(data, now)
    prior = future_count(previous, now) if previous is not None else 0
    if not current and not allow_empty:
        raise ValueError("Aucune sortie future publiable. Vérifier la couverture avant publication.")
    if prior >= 4 and current * 2 < prior and not (current == 0 and allow_empty):
        raise ValueError(f"Baisse de volume à vérifier : {prior} → {current} sorties actives.")


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    if len(payload) > MAX_BYTES:
        raise ValueError("Le catalogue dépasse la taille maximale acceptée par l’app.")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--previous-url")
    parser.add_argument("--allow-empty", action="store_true")
    args = parser.parse_args()
    now = dt.datetime.now(PARIS)
    try:
        sources = json.loads(args.sources.read_text(encoding="utf-8"))["openAgenda"]
        if not sources:
            raise ValueError("Sélectionner au moins un agenda public dans sources.json.")
        data = snapshot(sources, now, os.environ.get("OPENAGENDA_KEY", ""))
        previous = json.loads(args.output.read_text()) if args.output.exists() else None
        if args.previous_url:
            try:
                previous = read_json(args.previous_url)
            except HTTPError as error:
                if error.code != 404 or previous is not None:
                    raise
        validate_volume(data, previous, now, args.allow_empty)
        for days in (3, 30):
            limit = now.date() + dt.timedelta(days=days)
            counts = Counter(event["commune"] for event in data["events"]
                             if event["status"] == "announced" and parse_date(event["startsAt"]).date() < limit)
            print(f"{days} jours : {dict.fromkeys(COMMUNES.values(), 0) | counts}")
        write_atomic(args.output, data)
    except (OSError, URLError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Publication interrompue : {error}\n")


if __name__ == "__main__":
    main()
