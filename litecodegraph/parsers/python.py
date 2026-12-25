"""litecodegraph.parsers.python — Python language extractor."""
from __future__ import annotations
import re
from typing import Any, Optional, List, Dict, Set
from litecodegraph.parsers.common import Symbol, Edge, get_parser, node_text, dotted_to_file
