# Tạo video Muse

Tool chạy trên Windows: dán link YouTube, tool lấy **thumbnail làm ảnh tham chiếu + transcript**, nhờ Muse viết kịch bản cảnh rồi tạo một **video mới** (video dài hơn 10 giây thì ghép nhiều clip). Các tài khoản Muse được dùng **luân phiên** theo thứ tự bạn chọn. Video xong lưu vào thư viện, xem và tải ngay trong tool. Không đăng Facebook/WordPress.

## Cài và chạy

1. Giải nén thư mục tool.
2. Bấm đúp `Chay_WebAppWindows.bat`. Lần đầu tự cài Python và thư viện, mất vài phút.
3. Tool mở trang web tại `http://127.0.0.1:5260`.
4. Tab **Tài khoản Muse**: đăng nhập acc Muse (nạp file .txt). Tab **Tạo video**: tick các acc muốn luân phiên, dán link YouTube, bấm Thêm.

Cần Chrome hoặc Edge trên máy; ghép video dài cần `ffmpeg` có trong PATH.

## Dữ liệu

Mọi thứ riêng (acc Muse, cài đặt, hàng đợi, video) nằm trong `data/` cạnh thư mục `app`; video ở `data/videos/`. Thư mục này không nằm trong repo.

## Ghi nguồn

Thư mục `muse2api/` dựa trên [czg86389-hub/muse2api](https://github.com/czg86389-hub/muse2api) (MIT, xem `muse2api/LICENSE`), có chỉnh sửa (thêm `account_id` để ghim tài khoản cho từng video).
