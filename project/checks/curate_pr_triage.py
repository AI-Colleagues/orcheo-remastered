"""Historical local GitHub probe retired in ORCH-119.

The original probe is available in Git history. Hosted aliases are now
covered by tests/test_github_oauth.py and tests/test_github_pr.py.
"""

PAGE_SIZE = 100

def collect_pages(fetch, key=None):
    """Require complete, stable pages with unique IDs before using results."""
    items, ids, total = [], set(), None
    for page in range(1, 101):
        response = fetch(page)
        if key:
            count = response["total_count"]
            if total is not None and count != total:
                raise ValueError("Result count changed during pagination")
            total = count
            response = response[key]
        if not isinstance(response, list) or len(response) > PAGE_SIZE:
            raise ValueError("Invalid page")
        for item in response:
            if item["id"] in ids:
                raise ValueError("Repeated result during pagination")
            ids.add(item["id"])
            items.append(item)
        if len(response) < PAGE_SIZE:
            if total is not None and len(items) != total:
                raise ValueError("Incomplete result")
            return items
    raise ValueError("Pagination limit reached")



if __name__ == "__main__":
    raise SystemExit("Local GitHub curation is retired. See deploy/README.md.")
