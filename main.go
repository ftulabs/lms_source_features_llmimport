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
			questionText = formatMathHTML(questionText)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", questionText))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", questionText))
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

			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[Câu hỏi Kéo thả %d]]></text></name>\n", qNum))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", qText))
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
						if len(l) > 60 {
							title = fmt.Sprintf("Câu %d: %s...", qNum, l[:57])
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
			desc = strings.TrimSpace(strings.ReplaceAll(desc, "\n", "<br/>"))
			desc = formatMathHTML(desc)

			// Language detection
			crType := "python3"
			if strings.Contains(lowerBlock, "c++") || strings.Contains(lowerBlock, "cpp") || strings.Contains(lowerBlock, "#include") {
				crType = "cpp_program"
			}

			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", title))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", desc))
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
