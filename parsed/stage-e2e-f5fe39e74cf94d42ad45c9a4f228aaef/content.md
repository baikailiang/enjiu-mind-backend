## 漏洞基本信息

资产所在网段：互联网

漏洞 URL ：

https://dekt.yrctu.edu.cn/

## 1. 该漏洞是这个学校的一个小程序

![picture_1](picture_1.png)

> **图中文字**：黄水二课 政府 黄河水利职业技术大学 300+人最近使用 教育漏洞报告平台 氏上有它生 动活泼、丰富多彩。 微信咨询：moyansec

2. 他在登陆的时候由于这个手机号和姓名和学号也就是我可以通过拿到一个学生姓名和学号然后手机号填自己的获 取验证码来进行登陆这里给的测试账号学号：

## 2023070105&lt;br /&gt; 姓名 &lt;br /&gt; 马佳琦

![picture_2](picture_2.png)

> **图中文字**：Burp Project Intruder Repeater Window Help Burp Suite Professional v2023.5.1 - Temporary Project - licensed to surferxyz □ × Dashboard Target Proxy Intruder Repeater Collaborator Sequencer Decoder Comparer Logger Organizer Extensions Settings Learn HaE APIKit xia SQL_Plus CaA Knife 1 × 2 × 5 × 8 × 10 × 11 × + Q : Send Cancel < Target: https://dekt.yrctu.edu.cn HTTP/1 Request Response Inspector 三 × Pretty Raw Hex Marklnfo Chinese In ≡ Pretty Raw Hex Render MarkInfo In ≡ Request attributes 2 V 1 POST /seclass_boot/wx/api/miniapp/userInfo HTTP/1.1 "authorities":[ 3 Content-Length: 2 2 Host: dekt. yrctu. edu. cn "authority":"student" Request query parameters 0 V 4 Authorization: eyJhbGci0iJIUzUxMi J9.eyJsb2dpb191c2VyX2t1eSI6I jZkMjVmN Request cookies 0 WUzLTI1NTQtNGYx0S050TkwLWFiMzM4Y2U1NjkyNCJ9. 56YzorcW10 ncyjK8iu_pYW5B8b7wIsPRfvgi06V8q_Sa4JWgc4Yzs58DwQKwD3fN }, "userType":2, Request headers 15 V iYzFhZ7hg022bjpBzAiBNg "teacher":null, 5User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) "student": { Response headers 14 AppleWebKit/537.36 (KHTML, like Gecko) "id":33535, Chrome/132.0.0.0Safari/537.36 "xh":"2023070105", MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI "ksh":null, MiniProgramEnv/Windows WindowsWechat/WMPF "xm”：“马佳琦”， WindowsWechat(0x63090a13) "xb":1, UnifiedPCWindowsWechat(0xf254173b) XWEB/19027 "nj":"2023", 6 Xweb_xhr: 1 "njyx":"2023120700", 7Content-Type: application/json;charset=UTF-8 "sfzx":1, 8 Accept: */* "czxj":1, 9 Sec-Fetch-Site: cross-site "yjbyrq":nul1, 10 Sec-Fetch-Mode: cors "telnum":"19513570829", 11 Sec-Fetch-Dest: empty "csrq":null, 12 Referer: "sfzjh":"410724200412209612", https://servicewechat.com/wx7d2ef9a225400c97/55/page-f "sfzjlx":“身份证”， rame. html "zzmm":"其他”， 13 Accept-Encoding: gzip, deflate "mz" :null, 14Accept-Language: zh-CN, zh;q=0.9 "dwh":"120700", 15 Priority: u=1, i "dwmc"：“信息工程学院”， 16 Connection: close 17 "zymc”："2021人工智能技术应用（智能物联网）”， 18 { "bh":"20230701", "bjmc":"人工智能2301”， "sysf":null, "sylx":null, "x1":null, "sydq":null, 4 截图工具 "xz":null, ② ← Search... 0 matches ← → Search... 0 matches 教育漏洞报簧平台到屏幕截图 https://sro. sjtu. edu.on/ 屏幕截图已复制到剪贴 Done 微信咨询：moyansee

![picture_3](picture_3.png)

> **图中文字**：贯向水利酸業技術大学 A YELLOW RIVER CONSERVANCY TECHNICAL UNIVERSITY

![picture_4](picture_4.png)

> **图中文字**：第二课堂 请输入姓名 请输入学号/工号 请输入绑定的手机号码 请输入验证码 获取验证码 绑定 教育漏洞报告平台 https://src.sjtu. edu.cn/

然后拿自己的手机号来获取验证码成功登陆这里通过抓包返回了对应的 sfz 号手机号邮箱

![picture_5](picture_5.png)

> **图中文字**：Burp Project Intruder Repeater Window Help Burp Suite Professional v2023.5.1 - Temporary Project - licensed to surferxyz □ × Dashboard Target Proxy Intruder Repeater Collaborator Sequencer Decoder Comparer Logger Organizer Extensions Settings Learn HaE APIKit xia SQL_Plus CaA Knife 1 x 2 × 5 8 x 10 × 11 × + Q Send Cancel > Target: https://dekt.yrctu.edu.cn HTTP/1 Request Response Inspector × Pretty Raw Hex MarkInfo Chinese in Pretty Raw Hex Render MarkInfo 目 in Request attributes 2 V 1 POST /seclass_boot/wx/api/miniapp/userInfo HTTP/1.1 "authorities":[ 2 Host: dekt. yrctu. edu. cn 3 Content-Length: 2 { authority":"student" Request query parameters 0 V 4Authorization: eyJhbGci0iJIUzUxMiJ9.eyJsb2dpb191c2VyX2t1eSI6I jZkMjVmN ] } Request cookies 0 V WUzLTI1NTQtNGYx0S050TkwLWFiMzM4Y2U1NjkyNCJ9.56YzorcW10 }. ncyjK8iu_pYW5B8b7wIsPRfvgi06V8q_Sa4JWgc4Yzs58DwQKwD3fN "userType" :2, Request headers 15 V iYzFhZ7hg022bjpBzAiBNg "teacher":null, 5 User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) student": { Response headers 14 V AppleWebKit/537.36 (KHTML, like Gecko) "id":33535, Chrome/132.0.0.0Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B)NetType/WIFI "ksh":null, MiniProgramEnv/Windows WindowsWechat/WMPF "xm”："马佳琦”， WindowsWechat(0x63090al3) "xb":1, UnifiedPCWindowsWechat(0xf254173b) XWEB/19027 "nj":"2023", 6 Xweb xhr: 1 2277270 Content-Type: application/json;charset=UTF-8 "sfzx":1, 8 Accept: */* czxj":1, 9Sec-Fetch-Site: cross-site "yjbyrq":null, 10 Sec-Fetch-Mode: cors "telnum":"19513570829", 11 Sec-Fetch-Dest: empty "csrq":null,

![picture_6](picture_6.png)

> **图中文字**：12Referer: sfzjh:"410724200412209612", https://servicewechat.com/wx7d2ef9a225400c97/55/page-f sfzjlx"："身份证", rame. html zzmm"："其他"， 13Accept-Encoding: gzip, deflate mz":nul1, 14Accept-Language: zh-CN, zh;q=0.9 dwh":"120700", 15 Priority: u=1, i dwmc"："信息工程学院”， 16 Connection: close 17 zymc”："2021人工智能技术应用（智能物联网）”， 18 { bh":"20230701", 一 "bjmc"："人工智能2301"， sysf":nul1, sylx":null, x1":nul1, sydq":nul1, 截图工具 xz":nul1, 教育漏洞报告平台到屏幕截图 屏幕截图已复制到剪贴 ← ← Search... 0 matches ← ← Search... 0 matches https://sro.sjtu.edu.on/ Done 微信咨询：moyansec 标

然后在这个登陆后的这个功能点里抓包你能够拿到一整个班的姓名和学号

![picture_7](picture_7.png)

> **图中文字**：教月澜心报言十口 https://src.sjtu.edu.cn/ 班级成绩排名 微信咨询：moyansec

![picture_8](picture_8.png)

> **图中文字**：Burp Project Intruder Repeater Window Help Burp Suite Professional v2023.5.1 - Temporary Project - licensed to surferxyz □ × Dashboard Target Proxy Intruder Repeater Collaborator Sequencer Decoder Comparer Logger Organizer Extensions Settings Learn HaE APIKit xia SQL_Plus CaA Knife 1 × 2 × 5 × 8 × 10 × 11 × + Q : Send Cancel >7 Target: https://dekt.yrctu.edu.cn HTTP/1 Request Response 口 Inspector 三 × Pretty Raw Hex Marklnfo Chinese In ≡ Pretty Raw Hex Render Marklnfo in ≡ Request attributes 2 V 1 POST /seclass_boot/wx/api/miniapp/team/findBjcjpm 9X-XSS-Protection: 1; mode=block 2 Host: dekt. yrctu.edu.cn HTTP/1.1 11 Content-Security-Policy: default-src 'self' 10 Pragma: no-cache Request query parameters 0 V 3 Content-Length: 2 4 Authorization: data:;style-src'self' data: 'unsafe-inline';script-src 'self' data: 'unsafe-eval' Request cookies 0 V eyJhbGci0iJIUzUxMi J9.eyJsb2dpb191c2VyX2t1eSI6I jZkMjVmN WUzLTI1NTQtNGYx0S050TkwLWFiMzM4Y2U1NjkyNCJ9.56YzorcW10 'unsafe-inline'https://cdn. staticfile.org:font-src self'data: https://b. yzcdn. cn https://at. alicdn. com Request headers 15 V ncyjK8iu_pYW5B8b7wIsPRfvgi06V8q_Sa4JWgc4Yzs58DwQKwD3fN iYzFhZ7hg022bjpBzAiBNg Access-Control-Allow-Origin: * http://at. alicdn. com https://img. yzcdn. cn; Response headers 14 5 User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) 13X-Content-Type-Options: nosniff AppleWebKit/537.36 (KHTML, like Gecko) 14 Strict-Transport-Security: max-age=31536000 : Chrome/132.0.0.0Safari/537.36 includeSubDomains MicroMessenger/7.0.20.1781(0x6700143B)NetType/WIFI 15 Content-Length: 1631 MiniProgramEnv/Windows WindowsWechat/WMPF 16 WindowsWechat(0x63090a13) 17{ UnifiedPCWindowsWechat(Oxf254173b) XWEB/19027 "code":200, 6 Xweb_xhr: 1 msg”：“操作成功”， 7Content-Type: application/json;charset=UTF-8 "data": [ 8Accept: */* { 9Sec-Fetch-Site: cross-site "mc":1, 10 Sec-Fetch-Mode: cors "uname":"2023070110", 11 Sec-Fetch-Dest: empty "rname":"张子阳”， 12 Referer: "score":0.75 https://servicewechat.com/wx7d2ef9a225400c97/55/page-f rame. html 13 Accept-Encoding: gzip, deflate "mc":1, 14 Accept-Language: zh-CN, zh;q=0.9 "uname":"2023070122", 15 Priority: u=1, i "rname":“朱洪飞”， 16 Connection: close "score":0.75 17 18{ "mc":3, "uname":"2023070106", "rname":"苏江涛", "score":0.70 }. ← Search... 0 matches ③ Search... 0 matches 教育漏洞报告平台 https://src.sjtu.edu.cn/ Done 微信咨询5 09yasş992 millis

也就是说我可以通过国家奖学金这种公开信息来拿到一个班级其中一个学生的姓名和学号这里面有非常多的班级我 登陆其中一个人的账号不仅拿到对应的学生的敏感信息我还能拿到对应班级所有人的敏感信息因为只需要学号和姓 名就能够登陆我们甚至能拿到整个学校的学生的身份证和手机号

```
马佳琦 黄河水利职业技术大学 信息工程学院 人工智能技术服务 2023070105 2023年09月 BZK2025082081 程鑫鑫 黄河水利职业技术大学 信息工程学院 数字媒体应用技术 2023060411 2023年09月 BZK2025082082 李娜 黄河水利职业技术大学 商务与管理学院 电子商务 F 2023100530 2023年09月 BZK2025082083 申思雨 黄河水利职业技术大学 商务与管理学院 电子商务 2023100816 2023年09月 BZK2025082084 张嘉凡 黄河水利职业技术大学 国际教育学院 程技术（中外合作 2023050430 2023年09月 BZK2025082085 张哲 黄河水利职业技术大学 国际教育学院 程技术（中外合作 2023050625 2023年09月 BZK2025082086 赵文旭 黄河水利职业技术大学 国际教育学院 技术（中外合作办 2023051008 2023年09月 BZK2025082087 马巾媛 黄河水利职业技术大学土木与交通工程学院 建筑工程技术 2023020938 2023年09月 BZK2025082088 史依鹏 黄河水利职业技术大学土木与交通工程学院 建筑工程技术 A 2024021519 2024年09月 BZK2025082089 李俊佳 黄河水利职业技术大学土木与交通工程学院道路桥梁工程技术 2023021322 2023年09月 BZK2025082090 牛正勋 黄河水利职业技术+学+大与六通工程学院道路妖梁工程技术 CCCCCUVCUC 2024年09日 D7K2025092001
```

![picture_9](picture_9.png)

> **图中文字**：不止财 黄门小利职业仪小人子上个与义遇工性子阮迫蹈价木工性仪个 LVL4ULLJJL 2024405万 吴沛霖 黄河水利职业技术大学 旅游学院 旅游管理 2024110517 2024年09月 BZK2025082092 张慧媛 黄河水利职业技术大学 机械工程学院 工程机械运用技术 2024040934 2024年09月 BZK2025082093 甄雨行 黄河水利职业技术大学 机械工程学院 数控技术 2024040334 2024年09月 BZK2025082094 何松林 黄河水利职业技术大学 机械工程学院 新能源汽车技术 2024040728 2024年09月 BZK2025082095 周逸飞 黄河水利职业技术大学 机械工程学院 机电一体化技术 2024041836 2024年09月 BZK2025082096 董家佳 黄河水利职业技术大学 水利工程学院 造价（水利水电工 2023010209 2023年09月 BZK2025082097 张仰 黄河水利职业技术大学 水利工程学院 水利工程 2023010529 2023年09月 BZK2025082098 刘佳慧 黄河水利职业技术大学 水利工程学院 水利工程 2024010840 2024年09月 BZK2025082099 芦乔月 黄河水利职业技术大学 水利工程学院 水电工程技术 (检 2024011234 2024年09月 BZK2025082100 刘依菲 黄河水利职业技术大学 水利工程学院 水利水电建筑工程 2024011733 2024年09月 BZK2025082101 胡羽彤 黄河水利职业技术大学 水利工程学院 水文与水资源工程 2023011237 2023年09月 BZK2025082102 宋梓涵 黄河水利职业技术大学 水利工程学院 水文与水资源工程 2024012623 2024年09月 BZK2025082103 朱传博 黄河水利职业技术大学 测绘工程学院 工程测量技术 2023030407 2023年09月 BZK2025082104 陈浩然 黄河水利职业技术大学 测绘工程学院 无人机测绘技术 2024031401 2024年09月 BZK2025082105 陈婉音 黄河水利职业技术大学 测绘工程学院 测绘地理信息技术 2023031031 2023年09月 BZK2025082106 王祯仪 黄河水利职业技术大学 测绘工程学院 测绘工程技术 2023031303 2023年09月 BZK2025082107 董佳鑫 黄河水利职业技术大学 环境工程学院 杂修复与生态工程 2024060819 2024年09月 BZK2025082108 赵峰雪 黄河水利职业技术大学 环境工程学院 不境监测与治理技 2023060418 2023年09月 BZK2025082109 张磊 黄河水利职业技术大学 电气工程学院 发电厂及电力系统 2023080216 2023年09月 BZK2025082110 曹紫彤 黄河水利职业技术大学 电气工程学院 电气自动化技术 2024081533 2024年09月 BZK2025082111 亓世豪 黄河水利职业技术大学 电气工程学院 电气自动化技术 2024081721 教育漏洞报告平台2025082112 赵彤彤 黄河水利职业技术大学 艺术与设计学院 环境艺术设计 2023120415 htt23年09月c.372025082113 张一凡 黄河水利职业技术大学 金融与会计学院 大数据与会计 2023090345 微信咨询mBK2025082114 黄哲 黄河水利职业技术大学 金融与会计学院 居与会计（注册会计 2023090717 2023年09月BZK2025082115

## 在这个系统里还有一个文件上传功能点通过上传 html 文件内容为一个 xss 上传成功后访问对应页面

![picture_10](picture_10.png)

> **图中文字**：Burp Project Intruder Repeater Window Help Burp Suite Professional v2023.5.1 - Temporary Project - licensed to surferxyz 0 × Dashboard Target Proxy Intruder Repeater Collaborator Sequencer Decoder Comparer Logger Organizer Extensions Settings Learn HaE APIKit xia SQL_Plus CaA Knife 1 × 2 x 5 × 8 × 10 × 11 × + q : Send Cancel >| Target: https://dekt.yrctu.edu.cn HTTP/1 Request Response Inspector 三 × Pretty Raw Hex Marklnfo Chinese in ≡ Pretty Raw Hex Render Marklnfo in ≡ Request attributes 2 V iYzFhZ7hg022bjpBzAiBNg 11 Content-Security-Policy: default-src'self' 5 User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) data:;style-src'self' data: Request query parameters 0 V AppleWebKit/537.36 (KHTML, like Gecko) MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI Chrome/132.0.0.0 Safari/537.36 'self' data: https://b. yzcdn.cn https://at.alicdn.com 'unsafe-inline' https://cdn. staticfile.org:font-src Request body parameters 1 V MiniProgramEnv/Windows WindowsWechat/WMPF WindowsWechat(0x63090a13) 12Access-Control-Allow-Origin: * http://at.alicdn.com https://img. yzcdn. cn; Request cookies 0 V 6 Xweb_xhr: 1 UnifiedPCWindowsWechat(0xf254173b) XWEB/19027 13 X-Content-Type-Options: nosniff 14 Strict-Transport-Security: max-age=31536000 ; Request headers 15 V 7 Content-Type: multipart/form-data; includeSubDomains boundary=- -WebKitFormBoundaryH54T5SGBQeoGukgP 15 Content-Length: 433 Response headers 14 V 8Accept: */* 16 9Sec-Fetch-Site: cross-site 17{ 10 Sec-Fetch-Mode: cors "code":200, 11 Sec-Fetch-Dest: empty msg”：“操作成功”， 12 Referer: "data": { https://servicewechat.com/wx7d2ef9a225400c97/55/page-f "id":4618, rame. html "uuidName~:"19cea59d1f2742fe9c6786b22f8d07b4", 13 Accept-Encoding: gzip, deflate "realName":"1", 14 Accept-Language: zh-CN, zh;q=0.9 "sourcePath": 15 Priority: u=1, i "/resource/20260413/19cea59d1f2742fe9c6786b22f8d07 16 Connection: close b4. html", 17 "sourceSuffix":"html", 18 ------WebKitFormBoundaryH54T5SGBQeoGukgP "sourceSize":"75", 19 Content-Disposition: form-data; name="file"; filename= "remark" :null, "1. html" "createUser":70289, 20 Content-Type: image/png 21 "folderid":null, 22<html> "name":"1. html", 23<body> "url": 24测试XSS "https://dekt. yrctu. edu. cn/seclass_boot/upload/res 25<script>alert(' test')</script> ource/20260413/19cea59d1f2742fe9c6786b22f8d07b4. ht 26</body> ml″ 27</html> 28 -WebKitFormBoundaryH54T5SGBQeoGukgP-- "success":true 29 → Search... 0 matches Search... 0 matches 教育漏洞报告平台 https://src.sjtu.edu.cn/ Done 微信咨询01m8yaesę97 millis

## 访问对应页面能够进行弹窗这里还存在一个 xss 漏洞

![picture_11](picture_11.png)

> **图中文字**：置河水利配业技术×黄同水利职业技术×ICP/P地址/幢名值×新建标盈页 ×·字书就动编×晚一当认证 ×9证 dektyrctuedu.oy/s×dekt.yrctuedu.cn× 在线地码平台-搜×现产灯证系统 ×+ 0× ←https://dekt.yrctuedu.on/seclass_boot/upload/resource/20260413/19cea59d1f2742fe9c6786b2218d07b-4.html 0 e xss解剂进制换信急收集糖场和图料Agithu地项目视频联 dekt.yrctu.edu.cn显示 娴姻痕XSS

![picture_12](picture_12.png)

> **图中文字**：教育混洞报告平台 16℃ Q 搜索 中 httpa://aro.ajtu.edy

## 危害

该系统在登陆的时候由于没有将手机号和学号姓名绑定导致任意手机号都能够收取对应验证码从而实现一个任意登 陆进而泄露了大量敏感信息甚至会导致整个学校的学生一个敏感信息泄露

该文件上传接口没有对 html 做过滤从而导致了 xss 漏洞