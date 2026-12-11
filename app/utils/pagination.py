"""Server-side pagination for list pages -- one helper, one behaviour.

Every growing list in the app paginates through here so page size, bad
page handling and the template contract are identical everywhere:

* ``PER_PAGE`` rows per page (20, matching the Recycle Bin).
* A missing, non-numeric or out-of-range ``?page=`` is CLAMPED into the
  valid range instead of 404ing -- a bookmarked page 9 still shows the
  last page after rows are deleted.
* Totals come from a COUNT over the full filtered query; the page itself
  is one LIMIT/OFFSET query, so eager-loading options already on the
  query are preserved.

Templates render the bar with ``macros/pagination.html``, which carries
the current query string (filters, search, tabs) into every page link.
Pages with two lists pass a distinct ``param`` per list (e.g.
``cash_page`` / ``handover_page``).
"""
from flask import request

from app.utils.query_batch import count_of

PER_PAGE = 20


class Page:
    """One page of a list plus everything the pagination bar needs."""

    def __init__(self, items, total, page, per_page=PER_PAGE, param="page"):
        self.items = items
        self.total = total
        self.per_page = per_page
        self.param = param
        self.pages = max(1, (total + per_page - 1) // per_page)
        self.page = max(1, min(page, self.pages))

    @property
    def has_prev(self):
        return self.page > 1

    @property
    def has_next(self):
        return self.page < self.pages

    @property
    def prev_num(self):
        return self.page - 1

    @property
    def next_num(self):
        return self.page + 1

    @property
    def first(self):
        """1-based number of the first row on this page (0 when empty)."""
        return (self.page - 1) * self.per_page + 1 if self.total else 0

    @property
    def last(self):
        return min(self.page * self.per_page, self.total)

    def iter_pages(self, window=2):
        """Page numbers for the bar; ``None`` marks an ellipsis gap."""
        shown = [
            p
            for p in range(1, self.pages + 1)
            if p == 1 or p == self.pages or abs(p - self.page) <= window
        ]
        result = []
        for p in shown:
            if result and p - result[-1] > 1:
                result.append(None)
            result.append(p)
        return result


def _requested_page(param):
    try:
        return max(1, int(request.args.get(param, 1)))
    except (TypeError, ValueError):
        return 1


def paginate(query, per_page=PER_PAGE, param="page"):
    """Paginate a SQLAlchemy query (filters/order/options already applied).

    Note: ``count_of`` counts joined rows as ``query.count()`` does. For a
    DISTINCT list query, pass a query whose rows are already unique.
    """
    total = count_of(query).scalar() or 0
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(_requested_page(param), pages))
    items = query.limit(per_page).offset((page - 1) * per_page).all()
    return Page(items, total, page, per_page=per_page, param=param)


def paginate_list(items, per_page=PER_PAGE, param="page"):
    """Paginate an already-built list (derived/report rows)."""
    total = len(items)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(_requested_page(param), pages))
    start = (page - 1) * per_page
    return Page(items[start : start + per_page], total, page,
                per_page=per_page, param=param)
