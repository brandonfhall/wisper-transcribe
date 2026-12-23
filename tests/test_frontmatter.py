import pytest

from wisper_transcribe import frontmatter


def test_split_returns_the_metadata_and_the_body():
    assert frontmatter.split("---\ntitle: S1\nn: 2\n---\n\nBody --- text\n") == (
        {"title": "S1", "n": 2}, "Body --- text")


def test_empty_front_matter_is_no_metadata():
    assert frontmatter.split("---\n---\nBody") == ({}, "Body")


@pytest.mark.parametrize("text", [
    "", "Just text\n", "---\nnever closed", "---\njust a line\n---\nBody", "---\na: [\n---\nBody",
    "---\n!!python/object:os.system x\n---\nBody",
])
def test_anything_else_is_returned_unchanged(text):
    assert frontmatter.split(text) == ({}, text)
