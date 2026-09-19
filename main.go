package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"regexp"
)

type MoodleResponse struct {
	XML string `json:"xml"`
}

func formatMathHTML(text string) string {
	// Convert a_n to a<sub>n</sub> and 10^5 to 10<sup>5</sup>
	text = regexp.MustCompile(`_([a-zA-Z0-9]+)`).ReplaceAllString(text, "<sub>$1</sub>")
	text = regexp.MustCompile(`\^([a-zA-Z0-9]+)`).ReplaceAllString(text, "<sup>$1</sup>")
	return text
}

func parseTextToXML(text string) string {
	var xmlBuilder strings.Builder
	xmlBuilder.WriteString(`<?xml version="1.0" encoding="UTF-8"?>` + "\n<quiz>\n")

	// Split by "Câu" or "Câu hỏi"
	sections := regexp.MustCompile(`(?i)(Câu\s+\d+|Câu hỏi.*?:)`).Split(text, -1)
	headers := regexp.MustCompile(`(?i)(Câu\s+\d+|Câu hỏi.*?:)`).FindAllString(text, -1)

	for i := 1; i < len(sections); i++ {
		header := headers[i-1]
		content := strings.TrimSpace(sections[i])
		if content == "" { continue }

		if strings.Contains(strings.ToLower(header), "trắc nghiệm") || strings.Contains(strings.ToLower(content), "đáp án đúng:") {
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

			questionText = formatMathHTML(questionText)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", questionText))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", questionText))
			
			for _, ans := range answers {
				fraction := "0"
				if strings.HasPrefix(ans, correctAns+".") {
					fraction = "100"
				}
				ansText := strings.TrimSpace(ans[2:])
				xmlBuilder.WriteString(fmt.Sprintf("    <answer fraction=\"%s\">\n      <text><![CDATA[%s]]></text>\n    </answer>\n", fraction, ansText))
			}
			xmlBuilder.WriteString("  </question>\n")

		} else if strings.Contains(strings.ToLower(header), "kéo thả") || strings.Contains(strings.ToLower(content), "kéo thả:") {
			xmlBuilder.WriteString("  <question type=\"ddwtos\">\n")
			
			// Extract drag words
			dragWordsMatch := regexp.MustCompile(`\[(.*?)\]`).FindAllStringSubmatch(content, -1)
			
			qText := strings.Split(content, "Các từ để kéo thả:")[0]
			qText = strings.TrimSpace(strings.ReplaceAll(qText, "\n", "<br/>"))
			
			// Replace ____ with [[1]], [[2]]
			for j := 1; j <= len(dragWordsMatch); j++ {
				qText = strings.Replace(qText, "_____", fmt.Sprintf("[[%d]]", j), 1)
			}

			qText = formatMathHTML(qText)
			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[Câu hỏi Kéo thả]]></text></name>\n"))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", qText))

			for _, match := range dragWordsMatch {
				xmlBuilder.WriteString("    <dragbox>\n")
				xmlBuilder.WriteString(fmt.Sprintf("      <text><![CDATA[%s]]></text>\n", match[1]))
				xmlBuilder.WriteString("      <group>1</group>\n")
				xmlBuilder.WriteString("    </dragbox>\n")
			}
			xmlBuilder.WriteString("  </question>\n")

		} else if strings.Contains(strings.ToLower(header), "icpc") || strings.Contains(strings.ToLower(header), "coderunner") {
			xmlBuilder.WriteString("  <question type=\"coderunner\">\n")
			
			titleMatch := regexp.MustCompile(`Bài.*?\n|Tên bài toán:.*?\n`).FindString(content)
			title := strings.TrimSpace(strings.ReplaceAll(strings.ReplaceAll(titleMatch, "Tên bài toán:", ""), "\n", ""))
			if title == "" { title = "Bài toán Coderunner" }

			desc := strings.Split(content, "Testcase")[0]
			desc = strings.TrimSpace(strings.ReplaceAll(desc, "\n", "<br/>"))
			desc = formatMathHTML(desc)

			xmlBuilder.WriteString(fmt.Sprintf("    <name><text><![CDATA[%s]]></text></name>\n", title))
			xmlBuilder.WriteString(fmt.Sprintf("    <questiontext format=\"html\">\n      <text><![CDATA[<p>%s</p>]]></text>\n    </questiontext>\n", desc))
			xmlBuilder.WriteString("    <coderunnertype>cpp_program</coderunnertype>\n")
			xmlBuilder.WriteString("    <prototypetype>0</prototypetype>\n    <allornothing>1</allornothing>\n    <penalty>0</penalty>\n    <hidden>0</hidden>\n")
			xmlBuilder.WriteString("    <testcases>\n")

			testcaseBlocks := regexp.MustCompile(`(?s)Input:\s*(.*?)\s*Output:\s*(.*?)(?:Testcase|$)`).FindAllStringSubmatch(content, -1)
			
			for i, tc := range testcaseBlocks {
				if i == 0 && strings.Contains(desc, tc[0]) { continue } // Skip the main problem description I/O
				in := strings.TrimSpace(tc[1])
				out := strings.TrimSpace(tc[2])
				xmlBuilder.WriteString("      <testcase testtype=\"0\" useasexample=\"1\" hiderestiffail=\"0\" mark=\"1.0000000\">\n")
				xmlBuilder.WriteString("        <testcode><text><![CDATA[]]></text></testcode>\n")
				xmlBuilder.WriteString(fmt.Sprintf("        <stdin><text><![CDATA[%s]]></text></stdin>\n", in))
				xmlBuilder.WriteString(fmt.Sprintf("        <expected><text><![CDATA[%s]]></text></expected>\n", out))
				xmlBuilder.WriteString("        <extra><text><![CDATA[]]></text></extra>\n        <display><text><![CDATA[SHOW]]></text></display>\n")
				xmlBuilder.WriteString("      </testcase>\n")
			}
			xmlBuilder.WriteString("    </testcases>\n  </question>\n")
		}
	}
	xmlBuilder.WriteString("</quiz>")
	return xmlBuilder.String()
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
		tempFile, _ := os.CreateTemp("", "*.pdf")
		defer os.Remove(tempFile.Name())
		io.Copy(tempFile, file)
		
		out, err := exec.Command("pdftotext", tempFile.Name(), "-").Output()
		if err == nil {
			textContent = string(out)
		} else {
			textContent = "Failed to read PDF text"
		}
	} else {
		http.Error(w, "Please upload a PDF file for text extraction", http.StatusBadRequest)
		return
	}

	// Strip invalid XML control characters like form feed (\f) from pdftotext
	textContent = regexp.MustCompile("[\x00-\x08\x0B\x0C\x0E-\x1F]+").ReplaceAllString(textContent, "")

	xmlOutput := parseTextToXML(textContent)

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]string{"xml": xmlOutput})
}

func main() {
	http.HandleFunc("/api/v1/generate-xml-image", generateXMLFromImageHandler)
	fmt.Println("Server running on :8000")
	log.Fatal(http.ListenAndServe(":8000", nil))
}
