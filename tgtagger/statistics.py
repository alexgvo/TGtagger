"""Owner-only statistics: historical metrics, period navigation and PNG charts."""

import asyncio
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .i18n import tr
from .storage import METRICS

PERIODS = ("daily", "weekly", "monthly", "yearly", "allTime")


def period_start(period: str, date: datetime) -> datetime:
    day = date.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly":
        return day - timedelta(days=day.weekday())
    if period == "monthly":
        return day.replace(day=1)
    if period == "yearly":
        return day.replace(month=1, day=1)
    return day


def next_period(period: str, start: datetime) -> datetime:
    if period == "monthly":
        return (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    if period == "yearly":
        return start.replace(year=start.year + 1)
    return start + timedelta(days=7 if period == "weekly" else 1)


def counts(store, start: datetime, end: datetime) -> dict[str, int]:
    return store.statistics(start, end)


def render_graph(metrics: dict[str, int], path: Path):
    # Render only fixed local chart markup, without reading user images or
    # running a browser. The caption carries the same numbers.
    from html import escape

    from resvg_py import svg_to_bytes

    scale = max(max(metrics.values(), default=0), 1)
    rows = []
    for index, (name, value) in enumerate(metrics.items()):
        y = 90 + index * 36
        rows.append(
            f'<text x="20" y="{y + 17}">{escape(tr(name.replace("_", " ")))}</text>'
            f'<rect x="260" y="{y}" width="500" height="22" rx="4" fill="#e7edf0"/>'
            f'<rect x="260" y="{y}" width="{value / scale * 500:.2f}" height="22" rx="4" fill="#167a85"/>'
            f'<text x="780" y="{y + 17}">{value}</text>'
        )
    height = max(180, 110 + len(rows) * 36)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="{height}">'
        f'<rect width="900" height="{height}" fill="white"/><g font-family="sans-serif" font-size="17" fill="#15232b">'
        f'<text x="20" y="46" font-size="26">{escape(tr("TGtagger usage statistics"))}</text>'
        + "".join(rows)
        + "</g></svg>"
    )
    path.write_bytes(svg_to_bytes(svg_string=svg))


class Statistics:
    def __init__(self, store, telegram):
        self.store = store
        self.telegram = telegram
        self.lock = asyncio.Lock()

    async def show(self, owner: int, period: str = "daily", start: datetime | None = None, end: datetime | None = None):
        if period not in PERIODS:
            return
        now = datetime.now(UTC)
        if period == "allTime":
            start = self.store.first_registered_user() or period_start("daily", now)
            end = end or now + timedelta(seconds=1)
        else:
            start = period_start(period, start or now)
            end = end or next_period(period, start)
        if end <= start:
            raise ValueError("Invalid statistics range")
        values = counts(self.store, start, end)
        states = self.store.metric_states()
        displayed = {
            name: values[name]
            for name in METRICS
            if any(row["metric_name"] == name and row["metric_display"] for row in states)
        }
        caption = (
            tr("<b>TGtagger usage: {period}</b>\n").format(period=tr(period))
            + f"{start.date()} – {end.date()}\n"
            + "\n".join(f"{tr(name.replace('_', ' ')).capitalize()}: {value}" for name, value in values.items())
        )
        buttons = [[{"text": tr(key), "callback_data": f"/stats {key}"} for key in PERIODS]]
        if period != "allTime":
            prev, nxt = (
                int(period_start(period, start - timedelta(days=1)).timestamp()),
                int(next_period(period, start).timestamp()),
            )
            buttons.append(
                [
                    {"text": tr("← Previous"), "callback_data": f"/stats {period} {prev}"},
                    {"text": tr("Next →"), "callback_data": f"/stats {period} {nxt}"},
                ]
            )
        buttons.extend(
            [
                [
                    {
                        "text": ("✓ " if row["metric_display"] else "○ ") + tr(row["metric_name"].replace("_", " ")),
                        "callback_data": f"/toggle {row['metric_id']} /stats {period} {int(start.timestamp())} {int(end.timestamp())}",
                    }
                ]
                for row in states
            ]
        )
        async with self.lock:
            with tempfile.TemporaryDirectory() as directory:
                image = Path(directory) / "statistics.png"
                await asyncio.to_thread(render_graph, displayed, image)
                await self.telegram.send_photo(owner, image, caption, reply_markup={"inline_keyboard": buttons})

    async def callback(self, owner, data):
        args = data.split()
        try:
            if args[0] == "/toggle" and len(args) == 6 and args[2] == "/stats":
                self.store.toggle_metric(int(args[1]))
                period, date, finish = args[3:6]
            elif args[0] == "/stats":
                period = args[1] if len(args) > 1 else "daily"
                date = args[2] if len(args) > 2 else None
                finish = args[3] if len(args) > 3 else None
            else:
                return

            def timestamp(value):
                return (
                    datetime.fromtimestamp(int(value), UTC)
                    if value.lstrip("-").isdigit()
                    else datetime.fromisoformat(value)
                )

            start = timestamp(date) if date else None
            end = timestamp(finish) if finish else None
            # The original callback encoded an inclusive 23:59:59(.999) end.
            # New callbacks encode an exclusive boundary. Normalize old ones.
            if end and (end.hour, end.minute, end.second) == (23, 59, 59):
                end = end.replace(microsecond=0) + timedelta(seconds=1)
            await self.show(owner, period, start, end)
        except (ValueError, OverflowError, OSError):
            await self.telegram.send(owner, tr("Invalid statistics period."))
