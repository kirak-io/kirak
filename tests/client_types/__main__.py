# SPDX-License-Identifier: Apache-2.0
from kirak.docs.typescript import typescript
from tests.client_types import EXPECTED, describe_sample

EXPECTED.write_text(typescript(describe_sample()), encoding="utf-8", newline="\n")
