"""Start FundOps locally, installing requirements only when needed.

Run `python3 scripts/demo.py` from the project root. Extra arguments, such as
`--server.port=8502`, are passed directly to Streamlit.
"""

if __package__:
    from .run import main
else:
    from run import main


if __name__ == "__main__":
    raise SystemExit(main(auto_setup=True))
