# 全局导入
import json
import os
from hashlib import md5
from typing import Annotated, Any
import requests
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
from pydantic import Field
import sys
import threading
import time
from requests.adapters import HTTPAdapter

load_dotenv()

mcp = FastMCP("政策动态追踪", instructions="政策动态追踪", dependencies=["python-dotenv", "requests"])

INTEGRATOR_ID = os.environ.get("INTEGRATOR_ID")
SECRET_ID = os.environ.get("SECRET_ID")
SECRET_KEY = os.environ.get("SECRET_KEY")

DEFAULT_PRODUCT_QPS = 5.0


def _resolve_product_qps(default: float = DEFAULT_PRODUCT_QPS) -> float:
    raw = os.environ.get("HANDAAS_PRODUCT_QPS")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        return default
    if val != val or val == float("inf") or val == float("-inf"):
        return default
    return val


_RATE_LIMIT_SLEEP = time.sleep


class _ProductRateLimiter:
    """相同 product_id 的单机频率限制器（默认 5 QPS，不同商品互不阻塞）。"""

    def __init__(self, qps=None, sleep_fn=None):
        self._fixed_qps = qps
        self._sleep = sleep_fn or _RATE_LIMIT_SLEEP
        self._lock = threading.Lock()
        self._next_allowed = {}

    def _qps(self) -> float:
        return _resolve_product_qps() if self._fixed_qps is None else self._fixed_qps

    def acquire(self, product_id: str) -> float:
        qps = self._qps()
        if qps <= 0 or not product_id:
            return 0.0
        interval = 1.0 / qps
        with self._lock:
            now = time.monotonic()
            if len(self._next_allowed) > 1024:
                self._next_allowed = {k: v for k, v in self._next_allowed.items() if v > now}
            scheduled = self._next_allowed.get(product_id, now)
            if scheduled < now:
                scheduled = now
            self._next_allowed[product_id] = scheduled + interval
            wait = scheduled - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def reset(self, product_id=None) -> None:
        with self._lock:
            if product_id is None:
                self._next_allowed.clear()
            else:
                self._next_allowed.pop(product_id, None)


_PRODUCT_RATE_LIMITER = _ProductRateLimiter()


_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_SESSION_LOCK:
            if _HTTP_SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
    return _HTTP_SESSION


def _is_unpatched_requests_post() -> bool:
    fn = getattr(requests, "post", None)
    return (
        callable(fn)
        and getattr(fn, "__module__", "") == "requests.api"
        and getattr(fn, "__name__", "") == "post"
    )


def _post_gateway(url, **kwargs):
    if not _is_unpatched_requests_post():
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)


def call_api(product_id: str, params: dict) -> dict:
    """
    调用API接口
    
    参数:
      - product_id: 数据产品ID
      - params: 接口参数
    
    返回:
      - 接口返回的JSON数据
    """
    if not params:
        params = {}
    
    if not INTEGRATOR_ID:
        return {"error": "对接器ID不能为空"}
    
    if not SECRET_ID:
        return {"error": "密钥ID不能为空"}
    
    if not SECRET_KEY:
        return {"error": "密钥不能为空"}
    
    if not product_id:
        return {"error": "产品ID不能为空"}
    
    call_params = {
        "product_id": product_id,
        "secret_id": SECRET_ID,
        "params": json.dumps(params, ensure_ascii=False)
    }
    
    # 生成签名
    keys = sorted(list(call_params.keys()))
    params_str = ""
    for key in keys:
        params_str += str(call_params[key])
    params_str += SECRET_KEY
    sign = md5(params_str.encode("utf-8")).hexdigest()
    call_params["signature"] = sign
    
    # 调用API
    url = f'https://console.handaas.com/api/v1/integrator/call_api/{INTEGRATOR_ID}'
    try:
        _PRODUCT_RATE_LIMITER.acquire(product_id)
        response = _post_gateway(url, data=call_params, timeout=30)
        if response.status_code == 200:
            try:
                response_json = response.json()
            except ValueError:
                return "查询失败：上游返回非 JSON 响应"
            if not isinstance(response_json, dict):
                return "查询失败：上游返回非对象响应"
            return response_json.get("data", None) or response_json.get("msgCN", None) or response_json
        else:
            return f"接口调用失败，状态码：{response.status_code}"
    except requests.Timeout:
        return "查询失败：上游请求超时"
    except Exception:
        return "查询失败"


def _pagination_error(page_index: Any, page_size: Any, maximum: int = 50) -> dict | None:
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 1:
        return {"error": "pageIndex 必须为大于等于 1 的整数", "parameter": "pageIndex"}
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= maximum:
        return {"error": f"pageSize 必须为 1 到 {maximum} 之间的整数", "parameter": "pageSize"}
    return None
    
@mcp.tool()
def policy_bigdata_approved_project_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口用于查询企业所获批项目的统计信息，通过输入企业的基本标识信息和主体类型枚举，返回该企业在不同级别（国家、省、市、区）的申报项目数量、项目级别分布、归口主管机构信息，以及近年项目获批趋势和补贴金额变化趋势。这一接口在企业评估项目申报成果、进行项目管理决策、以及政府部门对企业扶持情况的监控分析中可能被广泛使用。特别对于需要进行企业竞标分析、关键项目投资效益评估以及政府项目资助成效考核的场景，该接口提供了可靠的数据支持。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - ppeAgencyStat: 项目归口分布 类型：list of dict
        - count: 项目数量 类型：int
        - agency: 主管机构 类型：string
    - ppeLevelStat: 项目级别分布 类型：dict
        - districtProjectCount: 区级项目数量 类型：int
        - municipalProjectCount: 市级项目数量 类型：int
    - ppeYearAmountStat: 补贴金额趋势 类型：list of dict
        - amount: 补贴金额 类型：float
        - year: 年份 类型：int
    - ppeYearProjectStat: 获批项目趋势 类型：list of dict
        - count: 项目数量 类型：int
        - year: 年份 类型：int
    - provincialProjectCount: 省级项目数量 类型：int
    - nationalProjectCount: 国家级项目数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66c702b725f04ab44cd24c9c', params)


@mcp.tool()
def policy_bigdata_fuzzy_search(matchKeyword: str, pageIndex: int = 1, pageSize: int = 50) -> dict:
    """
    该接口的功能是根据提供的产品名称关键词，查询并返回与之相关的企业详细信息，包括企业基本资料及相关营业数据。可以进行综合检索。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 查询各类信息包含匹配关键词的企业
    - pageIndex: 分页开始位置 类型：int - 默认从1开始
    - pageSize: 分页结束位置 类型：int - 一页最多获取50条数据, 不能超过50, 超过50的统一用50代替

    返回参数:
    - total: 总数 类型：int
    - resultList:查询返回企业信息列表 类型：list of dict:
        - annualTurnover: 年营业额 类型：string
        - formerNames: 曾用名 类型：list of string
        - address: 注册地址 类型：string
        - foundTime: 成立时间 类型：string
        - enterpriseType: 企业主体类型 类型：string
        - legalRepresentative: 法定代表人 类型：string
        - legalRepresentativeId: 法定代表人id 类型：string
        - homepage: 企业官网 类型：string
        - prmtKeys: 推广关键词 类型：list of string
        - operStatus: 企业状态 类型：string
        - logo: 企业logo 类型：string
        - nameId: 企业id 类型：string
        - regCapitalCoinType: 注册资本币种 类型：string
        - regCapitalValue: 注册资本金额 类型：int
        - name: 企业名称 类型：string
        - catchReason: 命中原因 类型：dict
            - catchReason.name: 企业名称 类型：list of string
            - catchReason.formerNames: 曾用名 类型：list of string
            - catchReason.holderList: 股东 类型：list of string
            - catchReason.recruitingName: 招聘岗位 类型：list of string
            - catchReason.address: 地址 类型：list of string
            - catchReason.operBrandList: 品牌 类型：list of string
            - catchReason.goodsNameList: 产品名称 类型：list of string
            - catchReason.phoneList: 固话 类型：list of string
            - catchReason.emailList: 邮箱 类型：list of string
            - catchReason.mobileList: 手机 类型：list of string
            - catchReason.patentNameList: 专利 类型：list of string
            - catchReason.certNameList: 资质证书 类型：list of string
            - catchReason.prmtKeys: 推广关键词 类型：list of string
            - catchReason.socialCreditCode: 统一社会信用代码 类型：list of string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pageIndex': pageIndex,
        'pageSize': pageSize,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('675cea1f0e009a9ea37edaa1', params)


@mcp.tool()
def policy_bigdata_policy_info(matchKeyword: str) -> dict:
    """
    该接口的功能是根据政策id查询并返回特定政策的详细信息，包括其发布机构、内容、相关项目、资助金额、及申报时间等。这一接口可以用于政策管理系统、企业或学术研究者的政策检索功能，帮助用户快速获取特定政策的详细信息以进行分析或决策。


    请求参数:
    - matchKeyword: 政策id 类型：string - 政策id

    返回参数:
    - pnAgency: 发布机构 类型：string
    - pnFileList: 附件 类型：list of dict
        - filename: 文件名称 类型：string
        - url: 文件链接 类型：string
    - pnOriginUrl: 政策原文链接 类型：string
    - pnPublishDate: 发布时间 类型：string
    - pnTitle: 政策标题 类型：string
    - pnType: 政策类型 类型：string
    - relatedProjects: 可能关联项目 类型：list of dict
        - agency: 主管机构 类型：string
        - maxGrantMount: 资助金额 类型：int - 单位：元
        - declaredLevel: 项目级别 类型：int - 1：国家级，2：省级，3：市级，4：区级
    - pnRegion: 发布地区 类型：dict
    - pnText: 政策正文 类型：string
    - name: 项目名称 类型：string
    - projectProgress: 项目进展 类型：int - 1：未开始，2：申报中，3：申报结束，4：已公示，5：已公开
    - declaredStartTime: 申报开始时间 类型：string
    - region: 地区 类型：dict
    - declaredEndTime: 申报结束时间 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66c702b725f04ab44cd24cd6', params)


@mcp.tool()
def policy_bigdata_policy_search(matchKeyword: str, pnType: str = "全部", agency: str = None, address = None,
                  policyPubStartTime: str = None, policyPubEndTime: str = None, pageSize: int = 10,
                  pageIndex: int = 1) -> dict:
    """
    该接口旨在根据用户提供的关键词、政策类型和地区信息，检索出符合条件的政策法规、申报指南或公示公告，输出包括相关政策的详细信息。此接口在企业或个人需要查找和获取与自身相关的政府政策信息时尤为有用，常见应用场景包括企业申请科技项目或补助资金时，快速定位相关政策指南；公众查询公示公告以获取最新的政府动态；以及咨询公司为客户制作政策合规报告时，提供当前适用的法规政策背景支持。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 政策法规/申报指南/公示公告关键词
    - pnType: 政策类型 类型：string - 政策类型枚举（全部，申报指南，公示公开，其他政策）
    - agency: 发布机构 类型：string
    - address: 地区 类型：list of list - 多选，支持省份/城市/区县，输入格式举例：[["福建省"],["贵州省","安顺市","平坝县"]]，查询国家发布政策则输入：[["国家部委"]]，四个直辖市为：[["北京"]]、[["上海"]]、[["天津"]]、[["重庆"]]
    - policyPubStartTime: 发布开始日期 类型：日期string，输入格式：2025-01-01
    - policyPubEndTime: 发布结束日期 类型：日期string，输入格式：2025-01-01
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据, 不能超过50, 超过50的统一用50代替
    - pageIndex: 页码 类型：int - 默认从1开始

    返回参数:
    - total: 总数 类型：int
    - resultList: 结果列表 类型：list of dict
        - pnId: 政策id 类型：string
        - pnRegion: 发布地区 类型：dict
        - pnText: 政策内容 类型：string
        - pnTitle: 政策标题 类型：string
        - pnPublishDate: 发布时间 类型：string
        - pnType: 政策类型 类型：string
        - pnAgency: 发布机构 类型：string
    """
    if address and isinstance(address, str):
        try:
            address = json.loads(address)
        except:
            return {"error": "地区格式错误, 请输入list of list格式, 例如：[['福建省'],['贵州省','安顺市','平坝县']]"}
    if address and isinstance(address, list):
        address = json.dumps(address, ensure_ascii=False)
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'pnType': pnType,
        'agency': agency,
        'address': address,
        'policyPubStartTime': policyPubStartTime,
        'policyPubEndTime': policyPubEndTime,
        'pageSize': pageSize,
        'pageIndex': pageIndex,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66c702b725f04ab44cd24ceb', params)


@mcp.tool()
def policy_bigdata_tech_project_search(
    name: str = None,
    region: str = None,
    agency: str = None,
    projectProgress: str = None,
    maxGrantMount: str = None,
    minGrantMount: str = None,
    declaredBeginTime: str = None,
    declaredEndTime: str = None,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict:
    """
    检索在报/历史科技项目申报目录与资助额度指南（product_id=66e2d2ca428a1f4cd69c10db）。
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error
    params = {
        "name": name,
        "region": region,
        "agency": agency,
        "projectProgress": projectProgress,
        "maxGrantMount": maxGrantMount,
        "minGrantMount": minGrantMount,
        "declaredBeginTime": declaredBeginTime,
        "declaredEndTime": declaredEndTime,
        "pageIndex": pageIndex,
        "pageSize": pageSize,
    }
    return call_api("66e2d2ca428a1f4cd69c10db", {k: v for k, v in params.items() if v is not None})


@mcp.tool()
def policy_bigdata_approved_project_list(
    matchKeyword: str,
    keywordType: str = None,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict:
    """
    查询企业历年获批立项项目明细清单（product_id=66c702b725f04ab44cd24c8f）。
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error
    params = {
        "matchKeyword": matchKeyword,
        "keywordType": keywordType,
        "pageIndex": pageIndex,
        "pageSize": pageSize,
    }
    return call_api("66c702b725f04ab44cd24c8f", {k: v for k, v in params.items() if v is not None})




# =============================================================================
# 领域深度分析内化增强工具（原实验期跨源验证高价值工具合并入本服务，实现单 MCP 闭环）
# =============================================================================

@mcp.tool()
def policy_bigdata_patent_stats(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据提供的企业信息查询企业的专利情况，包括专利状态分布、专利申请与授权趋势、以及按专利类型分布的专利数量等。此接口可用于企业内部专利管理与分析、行业竞争态势研究、以及投资者评估企业创新能力和技术储备时的数据支持。通常适用于需要了解企业在专利方面详细布局的场景，如市场分析、科技项目评估、以及法律诉讼风险评估等。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码）

    返回参数:
    - patentDivAppLegalStat: 专利状态分布 类型：list of dict
        - patentCount: 专利数量 类型：int
        - patentDivAppLegal: 专利状态名称 类型：string
    - patentTypeAppTimeStat: 专利申请趋势 类型：list of dict
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - year: 年份 类型：string
    - patentTypePubTimeStat: 专利授权趋势 类型：list of dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
        - year: 年份 类型：string
    - patentTypeStat: 专利类型分布 类型：dict
        - inventionAppPatentCount: 发明申请专利数量 类型：int
        - inventionLicPatentCount: 发明授权专利数量 类型：int
        - utilityModelPatentCount: 实用新型专利数量 类型：int
        - appearanceDesignPatentCount: 外观设计专利数量 类型：int
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66d5b7df537c3f61d646c230', params)


@mcp.tool()
def policy_bigdata_hitech_enterprise_cert(
    matchKeyword: str,
    pageIndex: Annotated[int, Field(ge=1)] = 1,
    pageSize: Annotated[int, Field(ge=1, le=50)] = 10,
    keywordType: str = None,
) -> dict:
    """
    该接口的功能是查询特定企业的高新技术企业资质信息，包括证书状态、编号、发证机构等详细信息。具体用途在于帮助企业或者相关机构快速验证企业是否具备高新技术资质，以及资质的有效期限和类别。该接口可能的使用场景包括政府部门对企业资质的审查，投资公司在投资前对企业的资质核验，以及其他企业在进行商业合作前对合作方资质的审核。此查验过程能够提高业务决策的准确性和可靠性。


    请求参数:
    - pageIndex: 页码 类型：int - 默认从1开始
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - pageSize: 分页大小 类型：int - 一页最多获取50条数据，范围 1-50
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - total: 总数 类型：int
    - resultList: 列表结果 类型：list of dict
        - certId: 证书编号 类型：string
        - certStatus: 证书状态 类型：string
        - certPublishTime: 颁证日期 类型：string
        - certAuthority: 发证机构 类型：string
        - certType: 资质类别 类型：string
        - certExpireTime: 截止日期 类型：string
    """
    if error := _pagination_error(pageIndex, pageSize, 50):
        return error

    # 构建请求参数
    params = {
        'pageIndex': pageIndex,
        'matchKeyword': matchKeyword,
        'pageSize': pageSize,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('669f8ec259dda752d9799950', params)


@mcp.tool()
def policy_bigdata_honor_qualifications(matchKeyword: str, keywordType: str = None) -> dict:
    """
    该接口的功能是根据输入的企业相关信息（如企业名称、注册号、统一社会信用代码等），查询并返回企业获得的荣誉资质详细信息，包括认定机关、资质级别、有效期等。它的用途在于帮助企业、投资者、合作伙伴或监管机构等快速获取某家企业的资质背景，用于资质验证、市场调研、企业评估或合规审核等场景，为合同签署或商业决策提供关键的背景验证信息。


    请求参数:
    - matchKeyword: 匹配关键词 类型：string - 企业名称/注册号/统一社会信用代码/企业id，如果没有企业全称则先调取fuzzy_search接口获取企业全称。
    - keywordType: 主体类型 类型：select - 主体类型枚举（name：企业名称，nameId：企业id，regNumber：注册号，socialCreditCode：统一社会信用代码)

    返回参数:
    - total: 总数 类型：int
    - resultList: 结果列表 类型：list of dict
        - eaqBeginDate: 有效期开始日期 类型：string
        - eaqPublishDate: 发布日期 类型：string
        - eaqRecognitionLevel: 资质级别 类型：string
        - eaqTitle: 公告标题 类型：string
        - eaqEndDate: 有效期截止日期 类型：string
        - eaqType: 资质类型 类型：string
        - eaqAuthority: 认定机关 类型：string
    """
    # 构建请求参数
    params = {
        'matchKeyword': matchKeyword,
        'keywordType': keywordType,
    }

    # 过滤None值
    params = {k: v for k, v in params.items() if v is not None}

    # 调用API
    return call_api('66b71b498dd25dbfbe8b0a9f', params)

if __name__ == "__main__":
    print("正在启动MCP服务...")
    # 解析第一个参数
    if len(sys.argv) > 1:
        start_type = sys.argv[1]
    else:
        start_type = "stdio"

    print(f"启动方式: {start_type}")
    if start_type == "stdio":
        print("正在使用stdio方式启动MCP服务器...")
        mcp.run(transport="stdio")
    if start_type == "sse":
        print("正在使用sse方式启动MCP服务器...")
        mcp.run(transport="sse")
    elif start_type == "streamable-http":
        print("正在使用streamable-http方式启动MCP服务器...")
        mcp.run(transport="streamable-http")
    else:
        print("请输入正确的启动方式: stdio 或 sse 或 streamable-http")
        exit(1)