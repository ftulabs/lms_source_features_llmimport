package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type MoodleResponse struct {
	XML string `json:"xml"`
}

func formatMathHTML(text string) string {
	text = regexp.MustCompile(`\b([a-zA-Z])_([a-zA-Z0-9]+)\b`).ReplaceAllString(text, "$1<sub>$2</sub>")
	text = regexp.MustCompile(`\^([a-zA-Z0-9]+)`).ReplaceAllString(text, "<sup>$1</sup>")
	return text
}

const aiNoticeHTML = `<div class="alert alert-warning" style="font-size:0.9em;color:#856404;background-color:#fff3cd;padding:6px;border-radius:4px;margin-bottom:8px;">⚠️ <em>Lưu ý: Nội dung câu hỏi được trích xuất tự động bằng AI. Giảng viên vui lòng rà soát lại (double-check) trước khi sử dụng.</em></div>`

func renderOTSLToHTML(otsl string) string {
	otsl = strings.TrimSpace(otsl)
	rows := strings.Split(otsl, "<nl>")
	var sb strings.Builder
	sb.WriteString(`<div style="overflow-x:auto;margin:10px 0;">` +
		`<table style="border-collapse:collapse;width:100%;max-width:700px;font-size:0.9em;background:#fff;border-radius:6px;overflow:hidden;border:1px solid #cbd5e1;"><tbody>`)

	for rIdx, row := range rows {
		row = strings.TrimSpace(row)
		if row == "" {
			continue
		}
		sb.WriteString("<tr>")
		tagRegex := regexp.MustCompile(`(<(?:fcel|ecel|lcel|ucel)>)`)
		indices := tagRegex.FindAllStringIndex(row, -1)
		if len(indices) == 0 {
			sb.WriteString(fmt.Sprintf(`<td style="border:1px solid #cbd5e1;padding:6px 10px;">%s</td>`, row))
		} else {
			for i, idx := range indices {
				tag := row[idx[0]:idx[1]]
				start := idx[1]
				end := len(row)
				if i+1 < len(indices) {
					end = indices[i+1][0]
				}
				cellContent := strings.TrimSpace(row[start:end])
				if tag == "<ecel>" {
					cellContent = "&nbsp;"
				}

				bg := "#fff"
				fw := "normal"
				align := "left"
				if rIdx == 0 {
					bg = "#f1f5f9"
					fw = "600"
				}
				if len(cellContent) <= 4 {
					align = "center"
				}
				sb.WriteString(fmt.Sprintf(`<td style="border:1px solid #cbd5e1;padding:6px 10px;background:%s;font-weight:%s;text-align:%s;color:#334155;">%s</td>`, bg, fw, align, cellContent))
			}
		}
		sb.WriteString("</tr>")
	}
	sb.WriteString(`</tbody></table></div>`)
	return sb.String()
}

func processContentWithTables(text string) string {
	if !strings.Contains(text, "<fcel>") {
		return text
	}
	tableRegex := regexp.MustCompile(`(?s)(?:<[feul]cel>|<nl>)[^<]*(?:(?:<[feul]cel>|<nl>)[^<]*)*`)
	return tableRegex.ReplaceAllStringFunc(text, func(m string) string {
		return renderOTSLToHTML(m)
	})
}

var (
	subRegex       = regexp.MustCompile(`(?i)^([a-z][\.\)]|\d+\.\d+\.?)\s*(.*)`)
	codeStartRegex = regexp.MustCompile(`(?i)(^struct\s+\w+|^typedef\s+|^#include|^class\s+\w+|def\s+\w+\(|^\w+\s*=\s*[\{\[])`)
)

func unwrapAndCleanLines(raw string) []string {

	rawLines := strings.Split(raw, "\n")
	var lines []string
	for _, l := range rawLines {
		t := strings.TrimSpace(l)
		if t == "" {
			continue
		}
		if len(lines) == 0 {
			lines = append(lines, t)
			continue
		}
		prev := lines[len(lines)-1]

		// Is current line a new block?
		isNewBlock := subRegex.MatchString(t) ||
			codeStartRegex.MatchString(t) ||
			strings.HasPrefix(t, "Input:") ||
			strings.HasPrefix(t, "Output:") ||
			strings.HasPrefix(t, "Ví dụ") ||
			strings.HasPrefix(t, "Testcase") ||
			strings.HasPrefix(t, "<fcel>") ||
			strings.HasPrefix(t, "Size ") ||
			strings.HasPrefix(t, "Gọi hàm")

		// Does prev end with sentence punctuation or code terminator?
		endsPunct := strings.HasSuffix(prev, ".") || strings.HasSuffix(prev, "!") || strings.HasSuffix(prev, "?") || strings.HasSuffix(prev, ";") || strings.HasSuffix(prev, "};") || strings.HasSuffix(prev, "}")

		// If prev ended with colon, check if t is a continuation like "Vừa phải ; ..."
		prevEndsColon := strings.HasSuffix(prev, ":")
		isThresholdContinuation := prevEndsColon && (strings.HasPrefix(t, "Vừa phải") || strings.HasPrefix(t, "Sang chảnh") || strings.HasPrefix(t, "Tiết kiệm") || strings.HasPrefix(t, "trên ") || strings.HasPrefix(t, "dưới "))

		if !isNewBlock && (!endsPunct || isThresholdContinuation) {
			lines[len(lines)-1] = prev + " " + t
		} else {
			lines = append(lines, t)
		}
	}
	return lines
}

func formatQuestionBodyHTML(title string, grade float64, rawContent string) string {
	var sb strings.Builder

	sb.WriteString(`<div class="problem-statement" style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:14.5px;line-height:1.65;color:#222;">`)

	bodyText := rawContent
	sampleIO := ""
	if strings.Contains(bodyText, "Ví dụ 1") || strings.Contains(bodyText, "Testcase 1") || (strings.Contains(bodyText, "Input:") && strings.Contains(bodyText, "Output:")) {
		loc := regexp.MustCompile(`(?i)(?:^|\n)(Ví dụ\s*\d+|Testcase\s*\d+|Input:)`).FindStringIndex(bodyText)
		if len(loc) > 0 {
			sampleIO = strings.TrimSpace(bodyText[loc[0]:])
			bodyText = strings.TrimSpace(bodyText[:loc[0]])
		}
	}

	lines := unwrapAndCleanLines(bodyText)
	var inCodeBlock bool
	var codeBuffer []string
	braceDepth := 0

	flushCode := func() {
		if len(codeBuffer) > 0 {
			codeText := strings.Join(codeBuffer, "\n")
			codeText = strings.ReplaceAll(codeText, "<", "&lt;")
			codeText = strings.ReplaceAll(codeText, ">", "&gt;")
			sb.WriteString(fmt.Sprintf(
				`<pre style="background:#f8f9fa;border:1px solid #e9ecef;border-left:3px solid #495057;padding:10px 14px;border-radius:3px;font-family:Consolas,'Lucida Console',Monaco,monospace;font-size:13px;line-height:1.45;overflow-x:auto;margin:12px 0;color:#212529;"><code>%s</code></pre>`,
				codeText,
			))
			codeBuffer = nil
		}
		inCodeBlock = false
		braceDepth = 0
	}

	var subTasks []struct{ label, text string }
	var currentSubLabel string
	var currentSubText []string

	flushSub := func() {
		if currentSubLabel != "" {
			fullSub := strings.Join(currentSubText, " ")
			fullSub = processContentWithTables(fullSub)
			fullSub = formatMathHTML(fullSub)
			subTasks = append(subTasks, struct{ label, text string }{currentSubLabel, fullSub})
			currentSubLabel = ""
			currentSubText = nil
		}
	}

	flushSubSection := func() {
		flushSub()
		if len(subTasks) > 0 {
			sb.WriteString(`<div style="font-weight:700;font-size:1.05em;margin:14px 0 6px 0;color:#111;">Yêu cầu:</div>`)
			sb.WriteString(`<ul style="margin:0 0 12px 0;padding-left:0;list-style-type:none;">`)
			for _, st := range subTasks {
				sb.WriteString(fmt.Sprintf(
					`<li style="margin:6px 0;line-height:1.65;"><strong style="font-weight:700;color:#111;margin-right:6px;">%s</strong> %s</li>`,
					st.label, st.text,
				))
			}
			sb.WriteString(`</ul>`)
			subTasks = nil
		}
	}

	hasNextCode := func(idx int) bool {
		for j := idx + 1; j < len(lines); j++ {
			nxt := strings.TrimSpace(lines[j])
			if nxt == "" {
				continue
			}
			return codeStartRegex.MatchString(nxt)
		}
		return false
	}

	var ruleItems []string
	flushRules := func() {
		if len(ruleItems) > 0 {
			sb.WriteString(`<ul style="margin:6px 0 12px 0;padding-left:22px;color:#222;">`)
			for _, r := range ruleItems {
				sb.WriteString(fmt.Sprintf(`<li style="margin:4px 0;line-height:1.65;">%s</li>`, r))
			}
			sb.WriteString(`</ul>`)
			ruleItems = nil
		}
	}

	for i := 0; i < len(lines); i++ {
		line := lines[i]
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			if inCodeBlock && len(codeBuffer) > 0 {
				codeBuffer = append(codeBuffer, "")
			}
			continue
		}

		lowerTrimmed := strings.ToLower(trimmed)

		// Detect Input section header
		if strings.HasPrefix(lowerTrimmed, "input:") || lowerTrimmed == "input" || strings.HasPrefix(lowerTrimmed, "đầu vào:") {
			flushCode()
			flushSubSection()
			flushRules()
			sb.WriteString(`<div style="font-weight:700;font-size:1.05em;margin:16px 0 6px 0;color:#111;">Input</div>`)
			contentAfter := strings.TrimSpace(regexp.MustCompile(`(?i)^(?:input|đầu vào):?\s*`).ReplaceAllString(trimmed, ""))
			if contentAfter != "" {
				sb.WriteString(fmt.Sprintf(`<p style="margin:0 0 10px 0;line-height:1.65;color:#222;">%s</p>`, formatMathHTML(contentAfter)))
			}
			continue
		}

		// Detect Output section header
		if strings.HasPrefix(lowerTrimmed, "output:") || lowerTrimmed == "output" || strings.HasPrefix(lowerTrimmed, "đầu ra:") || strings.HasPrefix(lowerTrimmed, "kết quả:") {
			flushCode()
			flushSubSection()
			flushRules()
			sb.WriteString(`<div style="font-weight:700;font-size:1.05em;margin:16px 0 6px 0;color:#111;">Output</div>`)
			contentAfter := strings.TrimSpace(regexp.MustCompile(`(?i)^(?:output|đầu ra|kết quả):?\s*`).ReplaceAllString(trimmed, ""))
			if contentAfter != "" {
				sb.WriteString(fmt.Sprintf(`<p style="margin:0 0 10px 0;line-height:1.65;color:#222;">%s</p>`, formatMathHTML(contentAfter)))
			}
			continue
		}

		// Detect code block start
		if !inCodeBlock && codeStartRegex.MatchString(trimmed) {
			flushSubSection()
			flushRules()
			inCodeBlock = true
			codeBuffer = append(codeBuffer, line)
			braceDepth += strings.Count(trimmed, "{") - strings.Count(trimmed, "}")
			if braceDepth <= 0 && strings.HasSuffix(trimmed, ";") && !hasNextCode(i) {
				flushCode()
			}
			continue
		}

		if inCodeBlock {
			codeBuffer = append(codeBuffer, line)
			braceDepth += strings.Count(trimmed, "{") - strings.Count(trimmed, "}")
			if braceDepth <= 0 && (strings.HasSuffix(trimmed, "};") || strings.HasSuffix(trimmed, "}") || strings.HasSuffix(trimmed, ";")) {
				if !hasNextCode(i) {
					flushCode()
				}
			}
			continue
		}

		// Check for sub-questions like a) or a. or 6.1.
		if subMatch := subRegex.FindStringSubmatch(trimmed); len(subMatch) > 2 {
			flushRules()
			flushSub()
			currentSubLabel = subMatch[1]
			currentSubText = append(currentSubText, subMatch[2])
			continue
		}

		if currentSubLabel != "" {
			currentSubText = append(currentSubText, trimmed)
			continue
		}

		flushSubSection()

		// Check for specifications / rules (starts with Size or bullet-like or contains ;)
		if strings.HasPrefix(trimmed, "Size ") || (strings.Contains(trimmed, ";") && !strings.Contains(trimmed, "(")) {
			pText := processContentWithTables(trimmed)
			pText = formatMathHTML(pText)
			ruleItems = append(ruleItems, pText)
			continue
		}

		flushRules()

		// Normal paragraph
		pText := processContentWithTables(trimmed)
		pText = formatMathHTML(pText)
		if strings.HasPrefix(pText, "<div style=\"overflow-x:auto") {
			sb.WriteString(pText)
		} else {
			sb.WriteString(fmt.Sprintf(`<p style="margin:0 0 10px 0;line-height:1.65;color:#222;">%s</p>`, pText))
		}
	}
	flushCode()
	flushSubSection()
	flushRules()

	if sampleIO != "" {
		testcaseBlocks := regexp.MustCompile(`(?s)Input:\s*(.*?)\s*Output:\s*(.*?)(?:Testcase|Ví dụ|$)`).FindAllStringSubmatch(sampleIO, -1)
		if len(testcaseBlocks) > 0 {
			sb.WriteString(`<div style="margin:18px 0;">`)
			sb.WriteString(`<div style="font-weight:700;font-size:1.05em;margin-bottom:6px;color:#111;">Ví dụ (Example)</div>`)
			sb.WriteString(`<table style="width:100%;max-width:650px;border-collapse:collapse;border:1px solid #b9b9b9;font-family:Consolas,'Lucida Console',Monaco,monospace;font-size:13px;">`)
			sb.WriteString(`<thead><tr style="background:#efefef;border-bottom:1px solid #b9b9b9;"><th style="padding:5px 10px;text-align:left;font-weight:bold;border-right:1px solid #b9b9b9;color:#333;width:50%;">input</th><th style="padding:5px 10px;text-align:left;font-weight:bold;color:#333;width:50%;">output</th></tr></thead><tbody>`)
			for _, tc := range testcaseBlocks {
				in := strings.TrimSpace(tc[1])
				out := strings.TrimSpace(tc[2])
				sb.WriteString(fmt.Sprintf(`<tr><td style="padding:8px 10px;vertical-align:top;border-right:1px solid #b9b9b9;background:#fff;white-space:pre-wrap;color:#000;">%s</td><td style="padding:8px 10px;vertical-align:top;background:#fff;white-space:pre-wrap;color:#000;">%s</td></tr>`, in, out))
			}
			sb.WriteString(`</tbody></table></div>`)
		}
	}

	sb.WriteString(`</div>`)
	return sb.String()
}

func parseTextToXML(text string) string {
	var xmlBuilder strings.Builder
	xmlBuilder.WriteString(`<?xml version="1.0" encoding="UTF-8"?>` + "\n<quiz>\n")

	// Strip form feeds and control characters
	text = regexp.MustCompile("[\x00-\x08\x0B\x0C\x0E-\x1F]+").ReplaceAllString(text, "\n")

	// Separate question part and solution part (e.g. # Câu 1, # Đáp án)
	solRegex := regexp.MustCompile(`(?i)(?:^|\n)#\s*Câu\s*1\b`)
	loc := solRegex.FindStringIndex(text)
	qPart := text
	if len(loc) > 0 {
		qPart = text[:loc[0]]
	}

	// Split questions: matches 'Câu 1 (1 điểm – CodeRunner):', 'Câu hỏi Trắc nghiệm:', 'Câu 1:', etc.
	qSplitRegex := regexp.MustCompile(`(?i)(?:^|\n)(Câu\s*\d+[^:\n]*:|Câu\s*\d+|Câu hỏi\s*[^:\n]*:|Bài\s*\d+[^:\n]*:)`)
	qBlocks := qSplitRegex.Split(qPart, -1)
	qHeaders := qSplitRegex.FindAllString(qPart, -1)

	for i := 0; i < len(qHeaders) && i+1 < len(qBlocks); i++ {
		header := strings.TrimSpace(qHeaders[i])
		content := strings.TrimSpace(qBlocks[i+1])
		if content == "" {
			continue
		}

		fullBlock := header + "\n" + content
		lowerBlock := strings.ToLower(fullBlock)

		// Extract question number if present
		numMatch := regexp.MustCompile(`\d+`).FindString(header)
		qNum := i + 1
		if numMatch != "" {
			if n, err := strconv.Atoi(numMatch); err == nil {
				qNum = n
			}
		}

		// Extract point/grade e.g. (1 điểm – CodeRunner) or (5 điểm)
		grade := 1.0
		gradeMatch := regexp.MustCompile(`(?i)(\d+(?:[.,]\d+)?)\s*điểm`).FindStringSubmatch(header)
		if len(gradeMatch) > 1 {
			gStr := strings.ReplaceAll(gradeMatch[1], ",", ".")
			if g, err := strconv.ParseFloat(gStr, 64); err == nil {
				grade = g
			}
		}

		// Check question type
		isMCQ := strings.Contains(lowerBlock, "trắc nghiệm") || strings.Contains(lowerBlock, "đáp án đúng:") || (strings.Contains(content, "A.") && strings.Contains(content, "B."))
		isDD := strings.Contains(lowerBlock, "kéo thả") || (strings.Contains(content, "_____") && strings.Contains(content, "["))
		isCodeRunner := strings.Contains(lowerBlock, "coderunner") || strings.Contains(lowerBlock, "icpc") || strings.Contains(lowerBlock, "lập trình")

		if isMCQ && !isCodeRunner {
			// Multichoice
			xmlBuilder.WriteString("  <question type=\"multichoice\">\n")
			lines := strings.Split(content, "\n")
			questionText := ""
			var answers []string
			correctAns := ""

			for _, line := range lines {
				line = strings.TrimSpace(line)
				if strings.HasPrefix(strings.ToLower(line), "đáp án đúng:") {
					correctAns = strings.TrimSpace(strings.Split(line, ":")[1])
				} else if regexp.MustCompile(`^[A-D]\.`).MatchString(line) {
					answers = append(answers, line)
				} else if line != "" && questionText == "" {
					questionText = line
				}
			}

			if questionText == "" {
				questionText = fmt.Sprintf("Câu hỏi %d", qNum)
			}
			qBodyHTML := fmt.Sprintf(
				`<div class="problem-statement" style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:14.5px;line-height:1.65;color:#222;"><p style="margin:0 0 10px 0;line-height:1.65;color:#222;">%s</p></div>`,
				formatMathHTML(questionText),
			)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", questionText))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </questiontext>\n", qBodyHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <generalfeedback format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </generalfeedback>\n", aiNoticeHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <defaultgrade>%.7f</defaultgrade>\n", grade))

			for _, ans := range answers {
				fraction := "0"
				if correctAns != "" && strings.HasPrefix(ans, correctAns+".") {
					fraction = "100"
				}
				ansText := strings.TrimSpace(ans[2:])
				xmlBuilder.WriteString(fmt.Sprintf("    <answer fraction=\"%s\">\n      <text><![CDATA[%s]]></text>\n    </answer>\n", fraction, ansText))
			}
			xmlBuilder.WriteString("  </question>\n")

		} else if isDD && !isCodeRunner {
			// Drag and drop onto text (ddwtos)
			xmlBuilder.WriteString("  <question type=\"ddwtos\">\n")
			dragWordsMatch := regexp.MustCompile(`\[(.*?)\]`).FindAllStringSubmatch(content, -1)

			qText := strings.Split(content, "Các từ để kéo thả:")[0]
			qText = strings.TrimSpace(strings.ReplaceAll(qText, "\n", "<br/>"))
			for j := 1; j <= len(dragWordsMatch); j++ {
				qText = strings.Replace(qText, "_____", fmt.Sprintf("[[%d]]", j), 1)
			}
			qText = formatMathHTML(qText)

			ddHTML := fmt.Sprintf(
				`<div class="problem-statement" style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:14.5px;line-height:1.65;color:#222;"><p style="margin:0 0 10px 0;line-height:1.75;color:#222;">%s</p></div>`,
				qText,
			)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[Câu hỏi Kéo thả %d]]></text></name>\n", qNum))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </questiontext>\n", ddHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <generalfeedback format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </generalfeedback>\n", aiNoticeHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <defaultgrade>%.7f</defaultgrade>\n", grade))

			for _, match := range dragWordsMatch {
				xmlBuilder.WriteString("    <dragbox>\n")
				xmlBuilder.WriteString(fmt.Sprintf("      <text><![CDATA[%s]]></text>\n", match[1]))
				xmlBuilder.WriteString("      <group>1</group>\n")
				xmlBuilder.WriteString("    </dragbox>\n")
			}
			xmlBuilder.WriteString("  </question>\n")

		} else {
			// CodeRunner
			xmlBuilder.WriteString("  <question type=\"coderunner\">\n")

			// Extract title
			lines := strings.Split(content, "\n")
			title := fmt.Sprintf("Câu %d", qNum)
			for _, l := range lines {
				l = strings.TrimSpace(l)
				if l != "" {
					if strings.HasPrefix(l, "Tên bài toán:") {
						title = strings.TrimSpace(strings.TrimPrefix(l, "Tên bài toán:"))
					} else if strings.HasPrefix(l, "Bài ") {
						title = l
					} else {
						l = strings.TrimSuffix(l, ":")
						runes := []rune(l)
						if len(runes) > 55 {
							title = fmt.Sprintf("Câu %d: %s...", qNum, string(runes[:52]))
						} else {
							title = fmt.Sprintf("Câu %d: %s", qNum, l)
						}
					}
					break
				}
			}

			// Description
			desc := content
			if strings.Contains(desc, "Testcase") {
				desc = strings.Split(desc, "Testcase")[0]
			}
			desc = strings.TrimSpace(desc)

			// Language detection
			crType := "python3"
			if strings.Contains(lowerBlock, "c++") || strings.Contains(lowerBlock, "cpp") || strings.Contains(lowerBlock, "#include") {
				crType = "cpp_program"
			}

			qBodyHTML := formatQuestionBodyHTML(title, grade, desc)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", title))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </questiontext>\n", qBodyHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <generalfeedback format=\"html\">\n      <text><![CDATA[%s]]></text>\n    </generalfeedback>\n", aiNoticeHTML))
			xmlBuilder.WriteString(fmt.Sprintf("    <coderunnertype>%s</coderunnertype>\n", crType))
			xmlBuilder.WriteString(fmt.Sprintf("    <defaultgrade>%.7f</defaultgrade>\n", grade))
			xmlBuilder.WriteString("    <prototypetype>0</prototypetype>\n    <allornothing>1</allornothing>\n    <penalty>0</penalty>\n    <hidden>0</hidden>\n")
			xmlBuilder.WriteString("    <testcases>\n")

			// Explicit testcases if available (e.g. Input:... Output:...)
			testcaseBlocks := regexp.MustCompile(`(?s)Input:\s*(.*?)\s*Output:\s*(.*?)(?:Testcase|Ví dụ|$)`).FindAllStringSubmatch(content, -1)
			for j, tc := range testcaseBlocks {
				if j == 0 && strings.Contains(desc, tc[0]) {
					continue
				}
				in := strings.TrimSpace(tc[1])
				out := strings.TrimSpace(tc[2])
				xmlBuilder.WriteString("      <testcase testtype=\"0\" useasexample=\"1\" hiderestiffail=\"0\" mark=\"1.0000000\">\n")
				xmlBuilder.WriteString("        <testcode><text><![CDATA[]]></text></testcode>\n")
				xmlBuilder.WriteString(fmt.Sprintf("        <stdin><text><![CDATA[%s]]></text></stdin>\n", in))
				xmlBuilder.WriteString(fmt.Sprintf("        <expected><text><![CDATA[%s]]></text></expected>\n", out))
				xmlBuilder.WriteString("        <extra><text><![CDATA[]]></text></extra>\n        <display><text><![CDATA[SHOW]]></text></display>\n")
				xmlBuilder.WriteString("      </testcase>\n")
			}
			xmlBuilder.WriteString("    </testcases>\n")
			xmlBuilder.WriteString("  </question>\n")
		}
	}

	xmlBuilder.WriteString("</quiz>")
	return xmlBuilder.String()
}

func performOCR(imagePath string) (string, error) {
	data, err := os.ReadFile(imagePath)
	if err != nil {
		return "", err
	}
	b64 := base64.StdEncoding.EncodeToString(data)

	ollamaHost := os.Getenv("OLLAMA_HOST")
	if ollamaHost == "" {
		ollamaHost = "http://localhost:11434"
	}

	modelName := os.Getenv("OCR_MODEL")
	if modelName == "" {
		modelName = "longwayxu/xiaomi-ocr-0:bf16"
	}

	reqBody := map[string]interface{}{
		"model":  modelName,
		"prompt": "Extract all information from the document image and represent it in markdown format. Formulas should be represented using LATEX.",
		"images": []string{b64},
		"stream": false,
	}
	jsonBytes, err := json.Marshal(reqBody)
	if err != nil {
		return "", err
	}

	client := &http.Client{Timeout: 180 * time.Second}
	resp, err := client.Post(ollamaHost+"/api/generate", "application/json", bytes.NewBuffer(jsonBytes))
	if err != nil {
		return "", fmt.Errorf("failed to contact OCR service (%s): %w", ollamaHost, err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("OCR service returned status %d", resp.StatusCode)
	}

	var res struct {
		Response string `json:"response"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&res); err != nil {
		return "", err
	}
	return res.Response, nil
}

func generateXMLFromImageHandler(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}

	file, header, err := r.FormFile("image")
	if err != nil {
		http.Error(w, "Missing file", http.StatusBadRequest)
		return
	}
	defer file.Close()

	ext := strings.ToLower(filepath.Ext(header.Filename))
	var textContent string

	if ext == ".pdf" {
		tempFile, err := os.CreateTemp("", "*.pdf")
		if err != nil {
			http.Error(w, "Failed to create temp file", http.StatusInternalServerError)
			return
		}
		defer os.Remove(tempFile.Name())
		io.Copy(tempFile, file)

		// 1. Native text extraction (poppler fast path)
		out, err := exec.Command("pdftotext", tempFile.Name(), "-").Output()
		if err == nil && len(strings.TrimSpace(string(out))) > 30 {
			textContent = string(out)
			log.Printf("Native text extraction succeeded (%d chars)\n", len(textContent))
		} else {
			// 2. Scanned PDF fallback: render pages to PNG and run Xiaomi-OCR-0
			log.Printf("PDF has no extractable text stream. Falling back to Xiaomi-OCR-0...\n")
			tempPrefix := tempFile.Name() + "_page"
			cmd := exec.Command("pdftoppm", "-png", "-r", "150", tempFile.Name(), tempPrefix)
			if err := cmd.Run(); err != nil {
				http.Error(w, fmt.Sprintf("Failed to rasterize PDF for OCR: %v", err), http.StatusInternalServerError)
				return
			}
			renderedPages, _ := filepath.Glob(tempPrefix + "-*.png")
			for _, pagePath := range renderedPages {
				defer os.Remove(pagePath)
				pageText, ocrErr := performOCR(pagePath)
				if ocrErr == nil {
					textContent += "\n" + pageText
				} else {
					log.Printf("OCR error on %s: %v\n", pagePath, ocrErr)
				}
			}
		}
	} else if ext == ".png" || ext == ".jpg" || ext == ".jpeg" {
		// Image direct OCR
		tempImg, err := os.CreateTemp("", "*"+ext)
		if err != nil {
			http.Error(w, "Failed to create temp file", http.StatusInternalServerError)
			return
		}
		defer os.Remove(tempImg.Name())
		io.Copy(tempImg, file)

		log.Printf("Image file detected (%s). Running Xiaomi-OCR-0...\n", ext)
		imgText, ocrErr := performOCR(tempImg.Name())
		if ocrErr != nil {
			http.Error(w, fmt.Sprintf("OCR failed: %v", ocrErr), http.StatusInternalServerError)
			return
		}
		textContent = imgText
	} else {
		http.Error(w, "Supported formats: .pdf, .png, .jpg, .jpeg", http.StatusBadRequest)
		return
	}

	log.Printf("Processing upload: %s, total extracted %d chars\n", header.Filename, len(textContent))

	xmlOutput := parseTextToXML(textContent)

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]string{"xml": xmlOutput})
}

func main() {
	http.HandleFunc("/api/v1/generate-xml-image", generateXMLFromImageHandler)
	fmt.Println("Server running on :8000")
	log.Fatal(http.ListenAndServe(":8000", nil))
}
