"""Strict Moodle 4.4 XML structural, semantic, and media-integrity validator."""

from __future__ import annotations

import base64
import re

from lxml import etree

from ..models import ValidationIssue, ValidationReport

SUPPORTED_QTYPES = {
    "category",
    "multichoice",
    "truefalse",
    "shortanswer",
    "numerical",
    "ddwtos",
    "match",
    "coderunner",
    "essay",
    "description",
    "multianswer",
    "calculated",
    "calculatedsimple",
    "calculatedmulti",
}

PLUGINFILE_RE = re.compile(r"@@PLUGINFILE@@/([^\"'\s<>]+)")


def validate_moodle_xml(xml_str: str) -> ValidationReport:
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
    by_type: dict[str, int] = {}
    embedded_figures = 0

    if not xml_str or not xml_str.strip():
        errors.append(ValidationIssue(severity="error", code="EMPTY_XML", message="XML payload is empty."))
        return ValidationReport(valid=False, errors=errors)

    try:
        root = etree.fromstring(xml_str.encode("utf-8"))
    except etree.XMLSyntaxError as exc:
        errors.append(ValidationIssue(severity="error", code="XML_SYNTAX_ERROR", message=str(exc)))
        return ValidationReport(valid=False, errors=errors)

    if root.tag != "quiz":
        errors.append(
            ValidationIssue(severity="error", code="INVALID_ROOT", message=f"Expected <quiz> root, got <{root.tag}>.")
        )
        return ValidationReport(valid=False, errors=errors)

    real_q_count = 0
    for idx, q_el in enumerate(root.findall("question"), 1):
        qtype = (q_el.get("type") or "").strip()
        if qtype not in SUPPORTED_QTYPES:
            errors.append(
                ValidationIssue(
                    severity="error",
                    question_index=idx,
                    code="UNKNOWN_QTYPE",
                    message=f"Unsupported Moodle question type '{qtype}'.",
                )
            )
            continue

        if qtype == "category":
            cat_txt = (q_el.findtext("category/text") or "").strip()
            if not cat_txt:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=idx,
                        code="EMPTY_CATEGORY",
                        message="Category question has empty <category><text>.",
                    )
                )
            continue

        real_q_count += 1
        by_type[qtype] = by_type.get(qtype, 0) + 1
        qname = (q_el.findtext("name/text") or "").strip()
        qtext = (q_el.findtext("questiontext/text") or "").strip()

        if not qname:
            errors.append(
                ValidationIssue(
                    severity="error",
                    question_index=real_q_count,
                    code="EMPTY_NAME",
                    message="Question has empty <name><text>.",
                )
            )
        if not qtext:
            errors.append(
                ValidationIssue(
                    severity="error",
                    question_index=real_q_count,
                    question_name=qname,
                    code="EMPTY_QUESTIONTEXT",
                    message="Question has empty <questiontext><text>.",
                )
            )

        dg = q_el.findtext("defaultgrade")
        if dg is not None:
            try:
                if float(dg) < 0:
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="NEGATIVE_GRADE",
                            message=f"Negative defaultgrade: {dg}",
                        )
                    )
            except ValueError:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="INVALID_GRADE",
                        message=f"Non-numeric defaultgrade: {dg}",
                    )
                )

        for container in (
            q_el.findall("questiontext")
            + q_el.findall("generalfeedback")
            + q_el.findall("answer")
            + q_el.findall("subquestion")
        ):
            html_body = container.findtext("text") or ""
            refs = set(PLUGINFILE_RE.findall(html_body))
            attached: dict[str, etree._Element] = {}
            for f_el in container.findall("file"):
                fname = (f_el.get("name") or "").strip()
                if not fname:
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="UNNAMED_FILE",
                            message="<file> element missing 'name' attribute.",
                        )
                    )
                    continue
                attached[fname] = f_el
                embedded_figures += 1
                if f_el.get("encoding") == "base64":
                    try:
                        decoded = base64.b64decode((f_el.text or "").strip(), validate=True)
                        if len(decoded) == 0:
                            raise ValueError("empty decoded bytes")
                    except Exception as exc:
                        errors.append(
                            ValidationIssue(
                                severity="error",
                                question_index=real_q_count,
                                question_name=qname,
                                code="INVALID_BASE64_FILE",
                                message=f"Invalid base64 data in <file name='{fname}'>: {exc}",
                            )
                        )
            for ref in refs:
                if ref not in attached:
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="MISSING_PLUGINFILE",
                            message=f"HTML references @@PLUGINFILE@@/{ref} without a matching <file>.",
                        )
                    )
            for fname in attached:
                if fname not in refs:
                    warnings.append(
                        ValidationIssue(
                            severity="warning",
                            question_index=real_q_count,
                            question_name=qname,
                            code="ORPHAN_FILE",
                            message=f"<file name='{fname}'> is attached but never referenced via @@PLUGINFILE@@.",
                        )
                    )

        if qtype == "multichoice":
            answers = q_el.findall("answer")
            if len(answers) < 2:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="MCQ_TOO_FEW_OPTIONS",
                        message=f"Multichoice requires at least 2 options, got {len(answers)}.",
                    )
                )
            empty_opts = sum(1 for a in answers if not (a.findtext("text") or "").strip())
            if empty_opts:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="MCQ_EMPTY_OPTION",
                        message=f"{empty_opts} multichoice option(s) have empty text.",
                    )
                )
            fracs: list[float] = []
            for a in answers:
                try:
                    fracs.append(float(a.get("fraction", "0")))
                except ValueError:
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="MCQ_INVALID_FRACTION",
                            message=f"Non-numeric fraction '{a.get('fraction')}'.",
                        )
                    )
            pos = [f for f in fracs if f > 0]
            single = (q_el.findtext("single") or "true").strip().lower() == "true"
            if not pos:
                warnings.append(
                    ValidationIssue(
                        severity="warning",
                        question_index=real_q_count,
                        question_name=qname,
                        code="MCQ_NO_ANSWER_KEY",
                        message="No option marked correct (requires manual answer key assignment).",
                    )
                )
            elif single:
                if not any(abs(f - 100.0) < 0.01 for f in pos):
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="MCQ_SINGLE_NO_100",
                            message=f"Single-choice question has positive fractions {pos} but none equals 100.",
                        )
                    )
            else:
                if abs(sum(pos) - 100.0) > 0.1:
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="MCQ_MULTI_SUM_NOT_100",
                            message=f"Multi-choice positive fractions sum to {sum(pos):.2f}, expected 100.",
                        )
                    )

        elif qtype == "truefalse":
            answers = q_el.findall("answer")
            texts = {(a.findtext("text") or "").strip().lower() for a in answers}
            if len(answers) != 2 or texts != {"true", "false"}:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="TF_INVALID_ANSWERS",
                        message="True/False must have exactly two answers: 'true' and 'false'.",
                    )
                )
            pos = [float(a.get("fraction", "0")) for a in answers if float(a.get("fraction", "0")) > 0]
            if not pos:
                warnings.append(
                    ValidationIssue(
                        severity="warning",
                        question_index=real_q_count,
                        question_name=qname,
                        code="TF_NO_ANSWER_KEY",
                        message="True/False question has no answer key set.",
                    )
                )

        elif qtype == "ddwtos":
            dboxes = q_el.findall("dragbox")
            placeholders = [int(m) for m in re.findall(r"\[\[(\d+)\]\]", qtext)]
            if not dboxes:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="DDWTOS_NO_DRAGBOX",
                        message="ddwtos question has no <dragbox> choices.",
                    )
                )
            if not placeholders:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="DDWTOS_NO_PLACEHOLDER",
                        message="ddwtos question stem has no [[n]] placeholders.",
                    )
                )
            for p in placeholders:
                if p < 1 or p > len(dboxes):
                    errors.append(
                        ValidationIssue(
                            severity="error",
                            question_index=real_q_count,
                            question_name=qname,
                            code="DDWTOS_OOB_PLACEHOLDER",
                            message=f"Placeholder [[{p}]] out of range for {len(dboxes)} dragbox(es).",
                        )
                    )

        elif qtype == "coderunner":
            cr_type = (q_el.findtext("coderunnertype") or "").strip()
            if not cr_type:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="CR_MISSING_TYPE",
                        message="CodeRunner question missing <coderunnertype>.",
                    )
                )
            tcs = q_el.findall("testcases/testcase")
            if not tcs:
                warnings.append(
                    ValidationIssue(
                        severity="warning",
                        question_index=real_q_count,
                        question_name=qname,
                        code="CR_NO_TESTCASES",
                        message="CodeRunner question has 0 testcases.",
                    )
                )

        elif qtype == "numerical":
            for a in q_el.findall("answer"):
                txt = (a.findtext("text") or "").strip()
                if txt:
                    try:
                        float(txt)
                    except ValueError:
                        errors.append(
                            ValidationIssue(
                                severity="error",
                                question_index=real_q_count,
                                question_name=qname,
                                code="NUMERICAL_NAN",
                                message=f"Numerical answer '{txt}' is not a valid number.",
                            )
                        )

        elif qtype == "match":
            subs = q_el.findall("subquestion")
            if len(subs) < 2:
                errors.append(
                    ValidationIssue(
                        severity="error",
                        question_index=real_q_count,
                        question_name=qname,
                        code="MATCH_TOO_FEW_PAIRS",
                        message=f"Match question requires at least 2 subquestions, got {len(subs)}.",
                    )
                )

    if real_q_count == 0:
        errors.append(
            ValidationIssue(
                severity="error",
                code="NO_QUESTIONS",
                message="Quiz XML contains 0 questions.",
            )
        )

    return ValidationReport(
        valid=len(errors) == 0,
        question_count=real_q_count,
        by_type=by_type,
        embedded_figures=embedded_figures,
        errors=errors,
        warnings=warnings,
    )
