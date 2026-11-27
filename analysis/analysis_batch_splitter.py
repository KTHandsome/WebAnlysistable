import re
from analysis.sample_category_filter import (
    detect_formal_sample_category,
    get_analysis_category
)


def is_ccv_row(row):

    role = (
        row.get(
            "role",
            ""
        )
        .strip()
        .upper()
    )

    return role == "CCV"


def is_icv_row(row):

    role = (
        row.get(
            "role",
            ""
        )
        .strip()
        .upper()
    )

    return role == "ICV"

def is_icbk_row(row):

    role = (
        row.get(
            "role",
            ""
        )
        .strip()
        .upper()
    )

    return role == "ICBK"


def is_ccbk_row(row):

    role = (
        row.get(
            "role",
            ""
        )
        .strip()
        .upper()
    )

    return role == "CCBK"


def detect_batch_category(rows):

    # stage36b2-mdl-by-id-v3
    # Older W330 imports assigned the role SAMPLE to MDL-N.
    # Do not inherit a previous W/G category across a separate MDL study.
    mdl_rows = [r for r in rows if str(r.get("role") or "").strip().upper() == "MDL"
                or re.match(r"^MDL(?:-|$|[0-9])", str(r.get("sample_id") or "").strip().upper())]
    if mdl_rows:
        formal_rows = [r for r in rows
                       if str(r.get("role") or "").strip().upper() == "SAMPLE"
                       and not re.match(r"^MDL(?:-|$|[0-9])", str(r.get("sample_id") or "").strip().upper())
                       and detect_formal_sample_category(r.get("sample_id", ""))]
        return "MIXED" if formal_rows else "MDL"

    categories = set()

    for row in rows:

        if (
            row.get(
                "role",
                ""
            )
            .strip()
            .upper()
            != "SAMPLE"
        ):
            continue

        sample_category = (
            detect_formal_sample_category(
                row.get(
                    "sample_id",
                    ""
                )
            )
        )

        if sample_category:

            categories.add(
                sample_category
            )

    if len(categories) == 1:
        return next(iter(categories))

    if len(categories) == 0:
        # stage36b2-mdl-explicit-category-v2
        # MDL is an independent verification, not a W/G sample batch.
        if any(
            str(row.get("role") or "").strip().upper() == "MDL"
            for row in rows
        ):
            return "MDL"
        return None

    return "MIXED"


def split_analysis_batches(rows):

    if not rows:
        return [], []

    pre_batch_rows = []

    icv_index = None
    icbk_index = None
    first_ccbk_index = None

    for index, row in enumerate(rows):

        if (
            icbk_index is None
            and is_icbk_row(row)
        ):
            icbk_index = index

        if (
            first_ccbk_index is None
            and is_ccbk_row(row)
        ):
            first_ccbk_index = index

        if is_icv_row(row):

            icv_index = index
            break

    # ========================================
    # 第一批起點判定
    #
    # 1. 有 ICV：
    #    維持原本邏輯，
    #    若前面有 ICBK，從 ICBK 開始。
    #
    # 2. 沒有 ICV：
    #    Manual 可能從既有批次邊界開始，
    #    此時允許由第一個 CCBK 開始切批。
    #
    # 3. ICV / CCBK 都沒有：
    #    不強行切批。
    # ========================================

    if icv_index is not None:

        if (
            icbk_index is not None
            and icbk_index < icv_index
        ):

            first_batch_start_index = (
                icbk_index
            )

        else:

            first_batch_start_index = (
                icv_index
            )

    elif first_ccbk_index is not None:

        first_batch_start_index = (
            first_ccbk_index
        )

    else:

        return [], rows.copy()

    # 此處只留下真正位於第一批之前的資料，
    # 例如 STANDARD
    pre_batch_rows = rows[
        :first_batch_start_index
    ]

    batches = []

    batch_start_index = (
        first_batch_start_index
    )

    batch_no = 1

    last_ccbk_index = None

    last_ccv_index = None

    for index in range(
        first_batch_start_index,
        len(rows)
    ):

        row = rows[index]

        if is_ccbk_row(row):

            last_ccbk_index = index

        if not is_ccv_row(row):
            continue

        batch_rows = rows[
            batch_start_index:
            index + 1
        ]

        batches.append(
            {
                "batch_no": batch_no,

                "start_check":
                    rows[
                        batch_start_index
                    ],

                "end_check":
                    row,

                "rows":
                    batch_rows,

                "batch_category":
                    detect_batch_category(
                        batch_rows
                    )
            }
        )

        last_ccv_index = index


        # 下一批應從前一批的 CCBK 開始，
        # 使 CCBK + CCV 同時成為相鄰兩批的
        # 邊界品質管制資料。
        if (
            last_ccbk_index is not None
            and last_ccbk_index
            > batch_start_index
        ):

            batch_start_index = (
                last_ccbk_index
            )

        else:

            # 若資料異常缺少 CCBK，
            # 至少退回以 CCV 作為下一批起點
            batch_start_index = index

        last_ccbk_index = None

       

        batch_no += 1

    # 只有最後一個 CCV 後面真的還有資料，
    # 才建立未完成批次。
    if (
        last_ccv_index is not None
        and last_ccv_index < len(rows) - 1
    ):

        trailing_rows = rows[
            batch_start_index:
        ]

        batches.append(
            {
                "batch_no": batch_no,

                "start_check":
                    rows[
                        batch_start_index
                    ],

                "end_check":
                    None,

                "rows":
                    trailing_rows,

                "batch_category":
                    detect_batch_category(
                        trailing_rows
                    ),

                "incomplete":
                    True
            }
        )

    # stage36b2-w330-terminal-qc-category-v1
    # A QC-only closing batch inherits the most recent unambiguous sample
    # category. Do NOT treat an unknown category as globally shared.
    last_sample_category = None
    for batch in batches:
        category = batch.get("batch_category")
        if category not in (None, "MIXED"):
            last_sample_category = category
        elif category is None and last_sample_category:
            batch["batch_category"] = last_sample_category

    return (
        batches,
        pre_batch_rows
    )

def get_row_analysis_category(row, batch_rows):
    role = str(row.get("role") or "").strip().upper()

    category = detect_formal_sample_category(
        row.get("sample_id", "")
    )

    if category is not None:
        return category

    if role not in {"DUP", "MS", "MSD"}:
        return category

    # 無類別前綴的 DUP-2 / MS-2 / MSD-2：
    # 向前找同一批次最近一筆正式樣品
    for index, candidate in enumerate(batch_rows):
        if candidate is not row:
            continue

        for previous in reversed(batch_rows[:index]):
            if str(previous.get("role") or "").strip().upper() != "SAMPLE":
                continue

            return detect_formal_sample_category(
                previous.get("sample_id", "")
            )

        break

    return None

def filter_batches_by_exam_no(
    rows,
    selected_exam_no
):

    selected_category = (
        get_analysis_category(
            selected_exam_no
        )
    )

    if selected_category is None:

        return rows.copy(), [], []

    (
        batches,
        pre_batch_rows
    ) = split_analysis_batches(
        rows
    )

    # 無法切批時，先不破壞原始資料
    if not batches:

        return rows.copy(), [], []

    included_rows = (
        pre_batch_rows.copy()
    )

    excluded_rows = []

    included_batches = []

    added_sequence_numbers = set()

    # 前置資料先登記
    for row in included_rows:

        sequence_no = row.get(
            "sequence_no"
        )

        added_sequence_numbers.add(
            sequence_no
        )

    for batch in batches:

        batch_category = (
            batch.get(
                "batch_category"
            )
        )

        

        # ========================================
        # Batch 類別篩選
        #
        # 1. 單一類別且符合目前分析類別：
        #    整批保留
        #
        # 2. MIXED：
        #    QA/QC 全部保留，
        #    正式 SAMPLE 僅保留目前分析類別
        #
        # 3. 其他類別：
        #    整批排除
        # ========================================

        if batch_category == "MIXED":

            filtered_batch_rows = []

            for row in batch["rows"]:

                role = (
                    row.get(
                        "role",
                        ""
                    )
                    .strip()
                    .upper()
                )

                # 共用品管資料直接保留；
                # 正式樣品及其 DUP/MS/MSD 必須進行類別篩選。
                if role not in {
                   "SAMPLE",
                   "DUP",
                   "MS",
                   "MSD"
                }:

                   filtered_batch_rows.append(
                    row
                   )

                   continue

                sample_category = get_row_analysis_category(row, batch["rows"])

                if sample_category == selected_category:

                    filtered_batch_rows.append(
                        row
                    )

                else:

                    excluded_row = row.copy()

                    excluded_row[
                        "exclude_reason"
                    ] = (
                        "正式樣品類別 "
                        + str(
                            sample_category
                        )
                        + " 與目前分析類別 "
                        + selected_category
                        + " 不符"
                    )

                    excluded_row[
                        "batch_no"
                    ] = batch[
                        "batch_no"
                    ]

                    excluded_rows.append(
                        excluded_row
                    )

            filtered_batch = batch.copy()

            filtered_batch[
                "rows"
            ] = filtered_batch_rows

            filtered_batch[
                "batch_category"
            ] = selected_category

            included_batches.append(
                filtered_batch
            )

            for row in filtered_batch_rows:

                sequence_no = (
                    row.get(
                        "sequence_no"
                    )
                )

                if (
                    sequence_no
                    in added_sequence_numbers
                ):
                    continue

                included_rows.append(
                    row
                )

                added_sequence_numbers.add(
                    sequence_no
                )

        elif batch_category == selected_category:
            # stage36b2: only a demonstrably matching batch may be retained.
            # Unknown-only batches without a preceding category are excluded.

            filtered_batch_rows = []

            for row in batch["rows"]:

                role = (
                    row.get(
                        "role",
                        ""
                    )
                    .strip()
                    .upper()
                )

                # 共用品管資料直接保留；
                # 正式樣品及其 DUP/MS/MSD 必須進行類別篩選。
                if role not in {
                   "SAMPLE",
                   "DUP",
                   "MS",
                   "MSD"
                }:

                    filtered_batch_rows.append(
                    row
                )

                    continue

                sample_category = get_row_analysis_category(row, batch["rows"])

                # 正式樣品必須明確屬於目前分析類別
                if sample_category == selected_category:

                    filtered_batch_rows.append(
                        row
                    )

                else:

                    excluded_row = row.copy()

                    excluded_row[
                        "exclude_reason"
                    ] = (
                        "正式樣品類別 "
                        + str(
                            sample_category
                        )
                        + " 與目前分析類別 "
                        + selected_category
                        + " 不符"
                    )

                    excluded_row[
                        "batch_no"
                    ] = batch[
                        "batch_no"
                    ]

                    excluded_rows.append(
                        excluded_row
                    )

            filtered_batch = batch.copy()

            filtered_batch[
                "rows"
            ] = filtered_batch_rows

            filtered_batch[
                "batch_category"
            ] = selected_category

            included_batches.append(
                filtered_batch
            )

            for row in filtered_batch_rows:

                sequence_no = (
                    row.get(
                        "sequence_no"
                    )
                )

                if (
                    sequence_no
                    in added_sequence_numbers
                ):
                    continue

                included_rows.append(
                    row
                )

                added_sequence_numbers.add(
                    sequence_no
                )

        else:

            for row in batch["rows"]:

                excluded_row = (
                    row.copy()
                )

                excluded_row[
                    "exclude_reason"
                ] = (
                    "分析批次類別 "
                    + str(
                        batch_category
                    )
                    + " 與目前分析類別 "
                    + selected_category
                    + " 不符"
                )

                excluded_row[
                    "batch_no"
                ] = batch[
                    "batch_no"
                ]

                excluded_rows.append(
                    excluded_row
                )

    return (
        included_rows,
        excluded_rows,
        included_batches
    )
