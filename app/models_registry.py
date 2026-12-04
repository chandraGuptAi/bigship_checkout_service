"""Imports every ORM model so ``Base.metadata`` is complete (Alembic, tests). Import order follows FK dependencies."""

from app.modules.accounts import models as account_models  # noqa: F401
from app.modules.address_fill import models as address_fill_models  # noqa: F401
from app.modules.address_intelligence import models as address_intelligence_models  # noqa: F401
from app.modules.address_intelligence import reference_models as postal_reference_models  # noqa: F401
from app.modules.audit import models as audit_models  # noqa: F401
from app.modules.authentication import models as auth_models  # noqa: F401
from app.modules.configuration import models as configuration_models  # noqa: F401
from app.modules.consent import models as consent_models  # noqa: F401
from app.modules.customer_identity import models as customer_identity_models  # noqa: F401
from app.modules.cx_risk import models as cx_risk_models  # noqa: F401
from app.modules.entitlement import models as entitlement_models  # noqa: F401
from app.modules.entitlement import usage_models  # noqa: F401
from app.modules.merchant import models as merchant_models  # noqa: F401
from app.modules.order_events import models as order_events_models  # noqa: F401
from app.modules.plugin_management import models as plugin_models  # noqa: F401
from app.modules.store import models as store_models  # noqa: F401
from app.modules.subscription import models as subscription_models  # noqa: F401
from app.modules.webhooks import models as webhook_models  # noqa: F401
