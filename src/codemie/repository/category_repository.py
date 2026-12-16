# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Repository for category database operations.
"""

import math
from typing import Any, Dict, List

from sqlmodel import Session, func, select

from codemie.repository.category_usage import count_category_usage
from codemie.rest_api.models.category import Category


class CategoryRepository:
    """Repository for category database operations"""

    @staticmethod
    def _query_for_name_sort(session: Session, page: int, per_page: int) -> List[Dict[str, Any]]:
        """
        Query categories sorted by name (optimized: paginate first, then count).
        """
        categories = list(
            session.exec(select(Category).order_by(Category.name.asc()).offset(page * per_page).limit(per_page)).all()
        )

        if not categories:
            return []

        usage = count_category_usage(session, [cat.id for cat in categories])

        return [
            {
                "id": cat.id,
                "name": cat.name,
                "description": cat.description,
                "date": cat.date,
                "update_date": cat.update_date,
                **usage[cat.id].as_counts(),
            }
            for cat in categories
        ]

    @staticmethod
    def get_by_ids(ids: list[str]) -> list[Category]:
        """Return Category objects whose IDs are in the given list."""
        with Session(Category.get_engine()) as session:
            return list(session.exec(select(Category).where(Category.id.in_(ids))).all())  # type: ignore[attr-defined]

    @staticmethod
    def query(page: int = 0, per_page: int = 10) -> Dict[str, Any]:
        """
        Query categories with usage counts (assistants, workflows, hosted apps), supporting pagination.

        Strategy:
        - Categories are sorted by name (alphabetically)
        - Paginate categories first, then calculate counts (efficient)

        Args:
            page: Page number (0-indexed)
            per_page: Number of items per page

        Returns:
            Dictionary containing:
                - categories: List of category dicts with counts
                - page: Current page number
                - per_page: Items per page
                - total: Total number of categories
                - pages: Total number of pages
        """
        with Session(Category.get_engine()) as session:
            # Get total count and calculate pages
            total = session.exec(select(func.count()).select_from(Category)).one()
            pages = math.ceil(total / per_page) if per_page > 0 else 1

            result_categories = CategoryRepository._query_for_name_sort(session, page, per_page)

            return {
                "categories": result_categories,
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": pages,
            }
