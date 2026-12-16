"""Independent knowledge retrieval. No SQL compilation or model API requests."""
__all__ = ['retrieve']


def retrieve(query, principal, k=5):
    from .service import borrow_configured_service

    with borrow_configured_service() as service:
        return service.retrieve(query, principal, k)
