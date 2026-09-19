import os
import glob
from fpdf import FPDF

thu_muc_cau_hoi = "/home/phanhbel/moodle_ai_import/kho_cau_hoi"
danh_sach_file = glob.glob(os.path.join(thu_muc_cau_hoi, "*.txt"))
danh_sach_file.sort()

pdf = FPDF()
pdf.add_page()
pdf.add_font("DejaVu", "", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", uni=True)

pdf.set_font("DejaVu", size=16)
pdf.cell(200, 10, txt="ĐỀ THI TỔNG HỢP CỦA TÔI", ln=True, align='C')
pdf.ln(10)

def them_cau_hoi_vao_pdf(duong_dan_file):
    with open(duong_dan_file, 'r', encoding='utf-8') as file:
        noi_dung = file.read()
    
    pdf.set_font("DejaVu", size=12)
    for line in noi_dung.split('\n'):
        pdf.multi_cell(0, 8, txt=line)
    
    pdf.ln(8)

for file_cau_hoi in danh_sach_file:
    them_cau_hoi_vao_pdf(file_cau_hoi)

file_xuat_ra = "/home/phanhbel/Downloads/De_Thi_Cua_Toi.pdf"
pdf.output(file_xuat_ra)
print(f"Thanh cong! PDF da luu tai: {file_xuat_ra}")
