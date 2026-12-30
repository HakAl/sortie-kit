# Task Brief Example

Implement `normalize_slug(text: str) -> str` in `src/slugs.py`:

- Convert ASCII letters to lowercase and replace runs of non-alphanumeric characters with a single hyphen (`-`).
- Strip leading and trailing hyphens.
- Raise `ValueError` when the normalized result would be empty (for example `""` or `"---"`).
- Preserve existing callers of `parse_path()` without changing its return format.

## Checks

- Run `pytest -q tests/test_slugs.py`.
- Verify punctuation-only input, mixed case, and repeated separators.
