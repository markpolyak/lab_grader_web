#!/usr/bin/env python
"""
Check that the service account can add a comment to a cell (Sheets API
`insertComment`), read it back and delete it. Use a test spreadsheet the
service account can edit, not a course one.

    python scripts/sheets-comment-probe.py SPREADSHEET_ID SHEET_TITLE C3 [--keep]

Credentials - the same file as the backend (CREDENTIALS_FILE, default
credentials.json). Without --keep the comment is deleted at the end.
"""

import argparse
import json
import os
import sys

import gspread
from gspread.utils import a1_to_rowcol
from oauth2client.service_account import ServiceAccountCredentials

SCOPE = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("spreadsheet_id")
    parser.add_argument("sheet_title")
    parser.add_argument("cell", help="A1 address, e.g. C3")
    parser.add_argument("--keep", action="store_true", help="do not delete the comment")
    parser.add_argument("--credentials", default=os.getenv("CREDENTIALS_FILE", "credentials.json"))
    args = parser.parse_args()

    creds = ServiceAccountCredentials.from_json_keyfile_name(args.credentials, SCOPE)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(args.spreadsheet_id)
    worksheet = spreadsheet.worksheet(args.sheet_title)
    row, col = a1_to_rowcol(args.cell)

    print(f"1. insertComment -> {args.sheet_title}!{args.cell} (sheetId {worksheet.id})")
    response = spreadsheet.batch_update({"requests": [{"insertComment": {
        "content": "lab_grader: проверка комментариев к ячейкам",
        "coordinate": {"sheetId": worksheet.id, "rowIndex": row - 1, "columnIndex": col - 1},
    }}]})
    print(json.dumps(response, ensure_ascii=False, indent=2))
    state = response.get("commentUpdateState")
    if state not in (None, "ALL_SAVED"):
        print(f"commentUpdateState={state} - the comment was not saved")
        return 1

    print("2. reading comments back")
    data = client.request(
        "get", f"https://sheets.googleapis.com/v4/spreadsheets/{args.spreadsheet_id}",
        params={
            "commentsViewMode": "COMMENTS_VIEW_MODE_INCLUDED",
            "fields": "comments,sheets(properties(sheetId,title),commentAnchors)",
        },
    ).json()
    mine = [c for c in data.get("comments", []) if c.get("headPost", {}).get("author", {}).get("me")]
    for c in mine:
        print(f"   {c['commentId']}: {c['headPost'].get('content')!r} anchor={c.get('anchorId')} status={c.get('status')}")
    anchors = [a for s in data.get("sheets", []) for a in s.get("commentAnchors", [])]
    print(f"   anchors: {json.dumps(anchors, ensure_ascii=False)}")

    if not args.keep and mine:
        print("3. deleteComment")
        last = mine[-1]["commentId"]
        print(json.dumps(spreadsheet.batch_update({"requests": [{"deleteComment": {"commentId": last}}]}),
                         ensure_ascii=False))
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
