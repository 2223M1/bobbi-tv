"""Names shared with the small public directory entry and the Home owner."""
class RailProperties:
    """Home rail revisions, scoping, section selection, and state keys."""

    STATE = "Bobbi.Rail.State"
    REASON = "Bobbi.Rail.Reason"
    REVISION = "Bobbi.Rail.Revision"
    SCOPE = "Bobbi.Rail.Scope"
    REVISION_PREFIX = "Bobbi.Rail.Revision."
    SCOPE_PREFIX = "Bobbi.Rail.Scope."
    ACCOUNT_PREFIX = "Bobbi.Rail.Account."
    CATALOG_RAIL_PREFIX = "bobbi.catalog.rail."
    RAIL = "BobbiRail"
    SECTION = "BobbiSection"
    PERSONAL_TAB = "BobbiPersonalTab"
    RESUME_WARM = "Bobbi.Rail.ResumeWarm"
    RESUME_BOOT = "Bobbi.Rail.ResumeBoot"
    STARTING = "Bobbi.Home.Starting"
    PUBLIC_VISIT = "Bobbi.Public.Visit"
    PUBLIC_PREFIX = "Bobbi.Public.Wall."

    @classmethod
    def revision_key(cls, rail_key: str) -> str:
        return f"{cls.REVISION_PREFIX}{rail_key}"

    @classmethod
    def scope_key(cls, rail_key: str) -> str:
        return f"{cls.SCOPE_PREFIX}{rail_key}"

    @classmethod
    def account_key(cls, rail_key: str) -> str:
        return f"{cls.ACCOUNT_PREFIX}{rail_key}"

    @classmethod
    def catalog_rail_key(cls, name: str) -> str:
        return f"{cls.CATALOG_RAIL_PREFIX}{name}"
