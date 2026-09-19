import sys
from fpdf import FPDF

pdf = FPDF()
pdf.add_page()
pdf.add_font("DejaVu", "", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", uni=True)
pdf.set_font("DejaVu", size=12)

content = """
ĐỀ THI KIỂM TRA TỔNG HỢP (MIX QUIZ)

Câu 1 (Câu hỏi Trắc nghiệm):
Ngôn ngữ lập trình nào sau đây là ngôn ngữ lập trình hướng đối tượng?
A. C
B. Python
C. Assembly
D. HTML
Đáp án đúng: B

Câu 2 (Câu hỏi Kéo thả điền từ):
Điền các từ thích hợp vào chỗ trống trong đoạn văn sau:
"Mặt trời mọc ở hướng _____ và lặn ở hướng _____."
Các từ để kéo thả: [Đông] [Tây]

Câu 3 (Câu hỏi CodeRunner Lập trình):
Tên bài toán: Tính tổng hai số nguyên a và b
Mô tả bài toán: Viết một chương trình bằng C++ để nhập vào hai số nguyên a và b, sau đó in ra tổng của chúng.
Input: Hai số nguyên a và b cách nhau bởi dấu cách.
Output: Một số nguyên duy nhất là tổng của a và b.

Ví dụ 1 (Testcase 1):
Input: 3 5
Output: 8

Ví dụ 2 (Testcase 2):
Input: 10 -2
Output: 8
"""

for line in content.split('\n'):
    pdf.cell(200, 10, txt=line, ln=True)

pdf.output("/home/phanhbel/Downloads/de_mix_test.pdf")
print("PDF created successfully!")
