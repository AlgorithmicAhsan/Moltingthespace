"""Offline tests. Events go to a temp file so they never mix into logs/events.jsonl."""
import os
import tempfile

os.environ.setdefault('MAS_EVENTS_PATH', os.path.join(tempfile.gettempdir(), 'mas_test_events.jsonl'))
