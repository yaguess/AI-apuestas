"""Reference example for the docstring and constant formats in this repository.

Not imported by anything: this file is the canonical style sample for the
conventions in `.github/copilot-instructions.md`. Class methods, pure functions,
dataclasses, and documented constants all follow the same format.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

# Beginning of a document body: Google Docs counts the first character of the
# body at index 1, so index 0 is never a valid insertion point.
DOCUMENT_BODY_START_INDEX = 1


@dataclass(frozen=True, slots=True)
class DocumentRef:
    """Identifier of a document stored in an external service.

    Parameters
    ----------
    document_id : str
        Service-assigned unique identifier of the document.
    title : str
        Human-readable title reported by the service.

    Note
    ----
    A record only. Fetching or editing the document belongs to the manager
    class, not here.
    """

    document_id: str
    title: str


class GoogleDocsManager:
    """Read and edit Google Docs documents through an authenticated client.

    Parameters
    ----------
    service : googleapiclient.discovery.Resource
        Authenticated Google Docs API service.

    Note
    ----
    The service must already be authenticated using valid Google credentials.
    Every method below performs exactly one API operation.
    """

    def __init__(self, service):
        self.service = service

    def create_document(self, title):
        """
        Create a new Google Docs document.

        Parameters
        ----------
        title : str
            Title of the document to create.

        Returns
        -------
        str
            ID of the newly created document.

        Raises
        ------
        googleapiclient.errors.HttpError
            If the Google Docs API request fails.

        Note
        ----
        The document is created in the user's Google Drive.
        """
        document = self.service.documents().create(
            body={"title": title}
        ).execute()

        return document["documentId"]

    def read_document(self, document_id):
        """
        Retrieve an existing Google Docs document.

        Parameters
        ----------
        document_id : str
            Unique identifier of the document.

        Returns
        -------
        dict
            Document resource returned by the Google Docs API.

        Raises
        ------
        googleapiclient.errors.HttpError
            If the document does not exist or access is denied.

        Note
        ----
        The returned dictionary contains the document structure,
        including its title and body content.
        """
        document = self.service.documents().get(
            documentId=document_id
        ).execute()

        return document

    def insert_text(self, document_id, text):
        """
        Insert text at the beginning of a Google Docs document.

        Parameters
        ----------
        document_id : str
            Unique identifier of the document.
        text : str
            Text to insert.

        Returns
        -------
        bool
            True if the operation completes successfully.

        Raises
        ------
        googleapiclient.errors.HttpError
            If the API request fails or the document cannot be edited.

        Note
        ----
        Google Docs uses index 1 as the beginning of the document
        body. Insertion can fail if the document structure does
        not permit the requested operation.
        """
        requests = [
            {
                "insertText": {
                    "location": {"index": DOCUMENT_BODY_START_INDEX},
                    "text": text,
                }
            }
        ]

        self.service.documents().batchUpdate(
            documentId=document_id,
            body={"requests": requests},
        ).execute()

        return True


def minimum_stake_for_free_bet(back_odds: Decimal, lay_odds: Decimal) -> Decimal:
    """
    Stake that makes a free bet return the same amount on either outcome.

    Parameters
    ----------
    back_odds : Decimal
        Decimal odds of the back side.
    lay_odds : Decimal
        Decimal odds of the lay side.

    Returns
    -------
    Decimal
        Stake in the same unit as the odds were quoted, quantized to cents.

    Raises
    ------
    ValueError
        If either odds value is not greater than 1.

    Note
    ----
    Pure function: no I/O and no rounding beyond the documented quantization,
    so it can be reused by any provider pipeline.
    """
    if back_odds <= 1 or lay_odds <= 1:
        raise ValueError("Odds must be greater than 1")

    return (back_odds / (back_odds + lay_odds)).quantize(Decimal("0.01"))
