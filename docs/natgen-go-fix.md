# Go source preservation in NatGen

NatGen tokenizes Go for training and can flatten the blank line after a
package clause. Projecting that token stream across the whole file previously
rejected an otherwise valid operand swap in `webhook.go`.

The adapter now calls the vendored Go operand-swap processor on the selected
comparison and writes the three replacement tokens at their original byte
offsets. Whitespace and comments between those tokens and elsewhere in the
file survive the edit. The other rewrite families also use source ranges.
A candidate must parse successfully before it enters the overlay.

Run the Go newline regression with the repository virtual environment.

```bash
PYTHONPATH=scripts/src .venv/bin/python -m unittest discover -s scripts/tests -p test_natgen_rewrites.py
```
