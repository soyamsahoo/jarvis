"""Unit tests for the parts of Mark LVII that can be tested without a session.

Run from the repository root:

    python -m unittest discover -s tests -v

The GUI is covered by a separate smoke check because creating a QApplication
inside the same process as the audio stack is not a test, it is a second app.
"""
