import base64
from datetime import UTC, datetime, timedelta

from .tables import days_ago as ago

TENANT_DOMAIN = "example.com"
PARTNER_DOMAIN = "partner.example"
GROUP_TYPE = "#microsoft.graph.group"
ZERO_ID = "00000000-0000-0000-0000-000000000000"
EXCHANGE = "00000002-0000-0ff1-ce00-000000000000"
SHAREPOINT = "00000003-0000-0ff1-ce00-000000000000"
TEAMS = "cc15fd57-2c6c-4117-a88c-83b1d56b4bbe"

USERS = [
    ("Alex", "Rivera", "Finance", True), ("Blair", "Chen", "Sales", True), ("Casey", "Morgan", "IT", True),
    ("Devon", "Patel", "Finance", True), ("Emery", "Novak", "Sales", True), ("Frankie", "Stone", "Sales", False),
]
DEVICES = [
    ("PC-1001", "Windows", 26100, 0, "compliant", 1, "Laptop 14", 0), ("PC-1002", "Windows", 26100, 1, "noncompliant", 2, "Laptop 14", 1),
    ("PC-1003", "Windows", 26100, 3, "inGracePeriod", 12, "Laptop 16", 2), ("PC-1004", "Windows", 22631, 0, "compliant", 1, "Desktop 5", 3),
    ("PC-1005", "Windows", 22631, 2, "compliant", 4, "Desktop 5", 4), ("PC-1006", "Windows", 22631, 5, "error", 58, "Mini 2", 5),
    ("PC-1007", "Windows", 26100, 0, "unknown", 3, "Laptop 16", 0), ("PHONE-01", "iOS", 0, 0, "compliant", 1, "Phone 9", 1),
    ("PHONE-02", "Android", 0, 0, "noncompliant", 3, "Phone A", 2), ("MAC-01", "macOS", 0, 0, "compliant", 1, "Book 13", 3),
    ("SRV-01", "Windows", 20348, 0, "unknown", 1, "Server 1", None),
]
OTHER_VERSIONS = {"iOS": "18.5", "Android": "15", "macOS": "15.5"}
AGENTS = {"PC-1004": "configurationManagerClientMdm", "PC-1005": "configurationManagerClientMdm", "PHONE-02": "googleCloudDevicePolicyController", "SRV-01": "msSense"}
GROUPS = [
    ("All Staff", "security", [0, 1, 2, 3, 4], ""), ("Finance", "security", [0, 3], ""), ("IT Admins", "security", [2], ""),
    ("Sales Team", "dynamic", [1, 4], '(user.mail -contains "@example.com") and (user.department -eq "Sales")'),
    ("Project Atlas", "unified", [0, 1], ""), ("News List", "mail", [0, 1, 2], ""),
    ("Pilot Devices", "security", [], ""), ("Head Office", "security", [3], ""),
    ("Manual Update Devices", "security", [], ""),
]
SKUS = [("SPE_E5", 10, 3), ("AAD_PREMIUM", 25, 2), ("VISIOCLIENT", 2, 1)]


def guid(kind: int, number: int) -> str:
    return f"{kind:08d}-0000-4000-8000-{number:012d}"


def release_dates() -> list[datetime]:
    today = datetime.now(UTC)
    dates = []
    year, month = today.year, today.month
    while len(dates) < 8:
        first = datetime(year, month, 1, 17, tzinfo=UTC)
        second_tuesday = first + timedelta(days=(1 - first.weekday()) % 7 + 7)
        if second_tuesday <= today:
            dates.append(second_tuesday)
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return dates


def revision(build: int, release: int) -> int:
    return (7600 if build == 26100 else 6200) - release * 330


def build_store() -> dict:
    store = {}
    _add_people(store)
    _add_devices(store)
    _add_licenses(store)
    _add_policies(store)
    _add_access(store)
    _add_updates(store)
    _add_tenant(store)
    return store


def _add_people(store: dict) -> None:
    users = [_user(index, *person) for index, person in enumerate(USERS)]
    for number, (name, days, state) in enumerate([("Gray Lopez", 200, "Accepted"), ("Harper Quinn", 45, "PendingAcceptance")], len(users)):
        first, last = name.split()
        address = f"{first}.{last}@{PARTNER_DOMAIN}".lower()
        users.append(
            _user(number, first, last, "", True)
            | {
                "userType": "Guest", "externalUserState": state, "createdDateTime": ago(days), "mail": address,
                "userPrincipalName": f"{address.replace('@', '_')}#EXT#@{TENANT_DOMAIN}", "proxyAddresses": [f"SMTP:{address}"],
            }
        )
    store["users"] = users
    store["groups"] = [_group(number, name, kind, rule) for number, (name, kind, _, rule) in enumerate(GROUPS)]
    members = {group["id"]: [users[index] for index in GROUPS[number][2]] for number, group in enumerate(store["groups"])}
    nested = {guid(3, 7): guid(3, 2)}
    for group in store["groups"]:
        inner = nested.get(group["id"])
        store[f"groups/{group['id']}/members"] = members[group["id"]] + [item for item in store["groups"] if item["id"] == inner]
        every = {user["id"]: user for user in members[group["id"]] + members.get(inner, [])}
        store[f"groups/{group['id']}/transitiveMembers"] = list(every.values())
    for user in users:
        for name, source in (("memberOf", "members"), ("transitiveMemberOf", "transitiveMembers")):
            store[f"users/{user['id']}/{name}"] = [
                group for group in store["groups"] if user in store[f"groups/{group['id']}/{source}"]
            ]


def _user(number: int, first: str, last: str, department: str, enabled: bool) -> dict:
    address = f"{first}.{last}@{TENANT_DOMAIN}".lower()
    return {
        "@odata.type": "#microsoft.graph.user", "id": guid(2, number), "displayName": f"{first} {last}", "givenName": first,
        "surname": last, "userPrincipalName": address, "mail": address, "proxyAddresses": [f"SMTP:{address}", f"smtp:{first.lower()}@{TENANT_DOMAIN}"],
        "accountEnabled": enabled, "userType": "Member", "department": department, "jobTitle": f"{department} Specialist" if department else "",
        "companyName": "Example Company", "officeLocation": "Building 1", "createdDateTime": ago(900 - number * 60), "externalUserState": None,
        "onPremisesSamAccountName": f"{first[0]}{last}".lower(), "onPremisesUserPrincipalName": address, "onPremisesDomainName": TENANT_DOMAIN,
        "onPremisesSyncEnabled": bool(department), "assignedLicenses": [], "licenseAssignmentStates": [],
    }


def _group(number: int, name: str, kind: str, rule: str) -> dict:
    mail = f"{name.replace(' ', '.')}@{TENANT_DOMAIN}".lower() if kind in ("unified", "mail") else None
    return {
        "@odata.type": GROUP_TYPE, "id": guid(3, number), "displayName": name,
        "groupTypes": {"unified": ["Unified"], "dynamic": ["DynamicMembership"]}.get(kind, []), "securityEnabled": kind in ("security", "dynamic"),
        "mailEnabled": mail is not None, "mail": mail, "proxyAddresses": [f"SMTP:{mail}"] if mail else [], "membershipRule": rule or None,
        "membershipRuleProcessingState": "On" if rule else None, "assignedLicenses": [], "createdDateTime": ago(700 - number * 30),
    }


def _add_devices(store: dict) -> None:
    store["deviceManagement/managedDevices"] = []
    store["devices"] = []
    store["deviceManagement/windowsAutopilotDeviceIdentities"] = []
    for number, device in enumerate(DEVICES):
        _add_device(store, number, *device)
    for members in ("members", "transitiveMembers"):
        store[f"groups/{guid(3, 6)}/{members}"] = [store["devices"][0], store["devices"][4]]
        store[f"groups/{guid(3, 8)}/{members}"] = [store["devices"][1]]


def _add_device(store: dict, number: int, name: str, system: str, build: int, release: int, compliance: str, days: int, model: str, owner: int | None) -> None:
    user = store["users"][owner] if owner is not None else {}
    device_id, entra_id = guid(1, number), guid(4, number)
    path = f"deviceManagement/managedDevices/{device_id}"
    version = f"10.0.{build}.{revision(build, release)}" if build else OTHER_VERSIONS[system]
    windows = system == "Windows" and name != "SRV-01"
    address = f"192.0.2.{10 + number}"
    store["deviceManagement/managedDevices"].append({
        "id": device_id, "deviceName": name, "azureADDeviceId": entra_id, "userId": user.get("id", ""),
        "userPrincipalName": user.get("userPrincipalName", ""), "userDisplayName": user.get("displayName", ""), "operatingSystem": system,
        "osVersion": version, "model": model, "manufacturer": "Contoso", "serialNumber": f"SMP{number + 1:04d}", "lastSyncDateTime": ago(days),
        "enrolledDateTime": ago(300 + number), "complianceState": compliance, "managementAgent": AGENTS.get(name, "mdm"),
        "managedDeviceOwnerType": "personal" if system == "Android" else "company", "isEncrypted": windows, "totalStorageSpaceInBytes": 512 * 10**9,
        "freeStorageSpaceInBytes": (8 + number * 30) * 10**9, "usersLoggedOn": [{"userId": user["id"], "lastLogOnDateTime": ago(days)}] if user else [],
        "hardwareInformation": {"wiredIPv4Addresses": [address] if windows and number % 2 == 0 else []},
    })
    attributes = {f"extensionAttribute{index}": None for index in range(1, 16)}
    attributes |= {"extensionAttribute1": "Head Office", "extensionAttribute11": "SAMPLE-HASH-PART-1"}
    store["devices"].append({
        "@odata.type": "#microsoft.graph.device", "id": guid(5, number), "deviceId": entra_id, "displayName": name, "operatingSystem": system,
        "operatingSystemVersion": version, "trustType": "ServerAd" if name in AGENTS else "AzureAd", "accountEnabled": True,
        "isCompliant": compliance == "compliant", "isManaged": name != "SRV-01", "approximateLastSignInDateTime": ago(days),
        "registrationDateTime": ago(300), "extensionAttributes": attributes,
    })
    store[f"{path}/users"] = [user] if user else []
    if windows:
        store["deviceManagement/windowsAutopilotDeviceIdentities"].append({
            "id": guid(6, number), "serialNumber": f"SMP{number + 1:04d}", "groupTag": "OFFICE", "enrollmentState": "enrolled",
            "userPrincipalName": user.get("userPrincipalName", ""), "lastContactedDateTime": ago(days), "managedDeviceId": device_id,
        })
    _add_device_details(store, path, number, compliance, days, windows, user)


def _add_device_details(store: dict, path: str, number: int, compliance: str, days: int, windows: bool, user: dict) -> None:
    store[f"{path}/detectedApps"] = [
        {"id": f"{app}-{number}", "displayName": app, "version": version, "publisher": publisher, "platform": "windows" if windows else "other", "sizeInByte": size}
        for app, version, publisher, size in [("Contoso Browser", f"131.0.{number}", "Contoso", 210_000_000), ("Fabrikam Reader", "24.2", "Fabrikam", 95_000_000), ("Northwind VPN", "5.1", "Northwind", 40_000_000)]
    ]
    failing = compliance in ("noncompliant", "inGracePeriod", "error")
    store[f"{path}/deviceCompliancePolicyStates"] = [
        {"id": guid(10, 0), "displayName": "Windows baseline compliance", "state": "nonCompliant" if failing else "compliant", "version": 3, "settingCount": 2, "platformType": "windows10AndLater"},
        {"id": guid(10, 1), "displayName": "Password compliance", "state": "compliant", "version": 1, "settingCount": 1, "platformType": "all"},
    ]
    store[f"{path}/deviceCompliancePolicyStates/{guid(10, 0)}/settingStates"] = [
        {"setting": "Windows10CompliancePolicy.BitLockerEnabled", "settingName": "BitLocker", "state": "nonCompliant" if failing else "compliant", "errorCode": 0, "errorDescription": None, "currentValue": "Disabled" if failing else "Enabled"},
        {"setting": "Windows10CompliancePolicy.SecureBootEnabled", "settingName": "Secure Boot", "state": "compliant", "errorCode": 0, "errorDescription": None, "currentValue": "Enabled"},
    ]
    store[f"{path}/deviceHealthScriptStates"] = [
        {"id": f"{guid(15, 0)}:{number}", "policyId": guid(15, 0), "policyName": "Clear temporary files", "detectionState": "fail" if failing else "success", "remediationState": "success" if failing else "skipped", "lastStateUpdateDateTime": ago(days), "preRemediationDetectionScriptOutput": f"Temp folder size: {number * 4 + 1} GB", "remediationScriptError": None, "postRemediationDetectionScriptOutput": "Temp folder size: 0 GB" if failing else None},
        {"id": f"{guid(15, 1)}:{number}", "policyId": guid(15, 1), "policyName": "Check disk health", "detectionState": "success", "remediationState": "skipped", "lastStateUpdateDateTime": ago(days), "preRemediationDetectionScriptOutput": "Disk status: OK", "remediationScriptError": None, "postRemediationDetectionScriptOutput": None},
    ] if windows else []
    if windows:
        store[f"{path}/windowsProtectionState"] = {
            "deviceState": "clean" if number != 1 else "fullScanPending", "malwareProtectionEnabled": True, "realTimeProtectionEnabled": number != 2,
            "networkInspectionSystemEnabled": True, "tamperProtectionEnabled": True, "signatureUpdateOverdue": number == 5, "quickScanOverdue": False,
            "fullScanOverdue": number == 1, "rebootRequired": False, "engineVersion": "1.1.25110.1", "signatureVersion": "1.439.120.0",
            "antiMalwareVersion": "4.18.25110.5", "lastQuickScanDateTime": ago(days), "lastFullScanDateTime": ago(days + 20), "lastReportedDateTime": ago(days), "productStatus": "noStatus",
        }
        store[f"{path}/windowsProtectionState/detectedMalwareState"] = [
            {"id": "1", "displayName": "Sample.TestFile", "severity": "low", "category": "testFile", "executionState": "blocked", "state": "cleaned", "threatState": "cleaned", "initialDetectionDateTime": ago(6), "lastStateChangeDateTime": ago(6), "detectionCount": 1}
        ] if number == 1 else []
    if user:
        store.setdefault(f"users/{user['id']}/mobileAppIntentAndStates", []).append({
            "id": guid(1, number), "userId": user["id"], "managedDeviceIdentifier": guid(1, number),
            "mobileAppList": [
                {"applicationId": guid(20, 0), "displayName": "Contoso Browser", "displayVersion": "131.0", "mobileAppIntent": "requiredInstall", "installState": "installed"},
                {"applicationId": guid(20, 1), "displayName": "Northwind VPN", "displayVersion": "5.1", "mobileAppIntent": "available", "installState": "failed" if number == 1 else "notInstalled"},
            ],
        })


def _add_licenses(store: dict) -> None:
    store["subscribedSkus"] = [
        {"id": guid(7, number), "skuId": guid(7, number), "skuPartNumber": part, "appliesTo": "User", "capabilityStatus": "Enabled", "consumedUnits": used, "prepaidUnits": {"enabled": bought, "suspended": 0, "warning": 0, "lockedOut": 0}}
        for number, (part, bought, used) in enumerate(SKUS)
    ]
    finance = guid(3, 1)
    grants = [(0, 0, finance, "Active"), (3, 0, finance, "Active"), (0, 0, None, "Active"), (2, 0, None, "Active"), (2, 1, None, "Active"), (4, 1, None, "Active"), (1, 2, None, "ActiveWithError")]
    for person, sku, group, state in grants:
        user = store["users"][person]
        sku_id = guid(7, sku)
        if sku_id not in [license["skuId"] for license in user["assignedLicenses"]]:
            user["assignedLicenses"].append({"skuId": sku_id, "disabledPlans": []})
        user["licenseAssignmentStates"].append({"skuId": sku_id, "assignedByGroup": group, "state": state, "error": "None" if state == "Active" else "DependencyViolation", "disabledPlans": []})
    store["groups"][1]["assignedLicenses"] = [{"skuId": guid(7, 0), "disabledPlans": []}]


def _include(group: int, exclude: bool = False, filter_id: str = ZERO_ID) -> dict:
    kind = "exclusionGroupAssignmentTarget" if exclude else "groupAssignmentTarget"
    return {"target": {"@odata.type": f"#microsoft.graph.{kind}", "groupId": guid(3, group), "deviceAndAppManagementAssignmentFilterId": filter_id, "deviceAndAppManagementAssignmentFilterType": "none" if filter_id == ZERO_ID else "include"}}


def _everyone(kind: str) -> dict:
    return {"target": {"@odata.type": f"#microsoft.graph.{kind}AssignmentTarget", "deviceAndAppManagementAssignmentFilterId": ZERO_ID, "deviceAndAppManagementAssignmentFilterType": "none"}}


def _script(body: str) -> str:
    return base64.b64encode(body.encode()).decode()


def _add_policies(store: dict) -> None:
    management, apps = "deviceManagement", "deviceAppManagement"
    rings = [
        ("Update ring - Pilot", 0, False, [_include(6)]), ("Update ring - Standard", 7, False, [_everyone("allDevices"), _include(6, exclude=True)]),
    ]
    entries = {
        f"{management}/deviceCompliancePolicies": [
            ({"@odata.type": "#microsoft.graph.windows10CompliancePolicy", "displayName": "Windows baseline compliance", "bitLockerEnabled": True, "secureBootEnabled": True, "osMinimumVersion": "10.0.22631.0"}, [_everyone("allDevices")]),
            ({"@odata.type": "#microsoft.graph.iosCompliancePolicy", "displayName": "Password compliance", "passcodeRequired": True, "passcodeMinimumLength": 6}, [_include(0)]),
        ],
        f"{management}/deviceConfigurations": [
            ({"@odata.type": "#microsoft.graph.windows10GeneralConfiguration", "displayName": "Windows restrictions", "cameraBlocked": False, "screenCaptureBlocked": True}, [_include(0), _include(2, exclude=True)]),
            *[
                ({"@odata.type": "#microsoft.graph.windowsUpdateForBusinessConfiguration", "displayName": name, "qualityUpdatesDeferralPeriodInDays": days, "featureUpdatesDeferralPeriodInDays": 30, "qualityUpdatesPaused": paused, "deadlineForQualityUpdatesInDays": 3, "deadlineGracePeriodInDays": 2}, assigned)
                for name, days, paused, assigned in rings
            ],
        ],
        f"{management}/configurationPolicies": [
            ({"name": "Browser settings", "platforms": "windows10", "technologies": "mdm", "settingCount": 2, "templateReference": {"templateFamily": "none"}}, [_include(0, filter_id=guid(17, 0))]),
            ({"name": "Firewall", "platforms": "windows10", "technologies": "mdm", "settingCount": 1, "templateReference": {"templateFamily": "endpointSecurityFirewall"}}, []),
        ],
        f"{management}/groupPolicyConfigurations": [({"displayName": "Office templates", "policyConfigurationIngestionType": "builtIn"}, [_include(1)])],
        f"{management}/deviceManagementScripts": [({"displayName": "Set time zone", "fileName": "Set-TimeZone.ps1", "runAsAccount": "system", "scriptContent": _script("Set-TimeZone -Id 'UTC'\n")}, [_everyone("allDevices")])],
        f"{management}/deviceHealthScripts": [
            ({"displayName": "Clear temporary files", "publisher": "Example Company", "version": "2", "isGlobalScript": False, "detectionScriptContent": _script("exit 1\n"), "remediationScriptContent": _script("Write-Output 'Cleaned'\n")}, [_everyone("allDevices")]),
            ({"displayName": "Check disk health", "publisher": "Example Company", "version": "1", "isGlobalScript": False, "detectionScriptContent": _script("Get-PhysicalDisk\n"), "remediationScriptContent": ""}, [_include(6)]),
        ],
        f"{management}/deviceComplianceScripts": [({"displayName": "Detect antivirus", "publisher": "Example Company", "version": "1", "detectionScriptContent": _script("Get-MpComputerStatus\n")}, [])],
        f"{apps}/iosManagedAppProtections": [({"displayName": "iOS app protection", "pinRequired": True, "minimumPinLength": 6, "version": "1"}, [_include(0)])],
        f"{apps}/androidManagedAppProtections": [({"displayName": "Android app protection", "pinRequired": True, "screenCaptureBlocked": True, "version": "1"}, [_include(0)])],
        f"{apps}/windowsManagedAppProtections": [({"displayName": "Windows app protection", "printBlocked": True, "version": "1"}, [_include(1)])],
        f"{apps}/policySets": [({"displayName": "Starter set", "description": "Apps and policies for new staff", "status": "success"}, [])],
        f"{management}/assignmentFilters": [({"displayName": "Company laptops", "platform": "windows10AndLater", "rule": '(device.deviceOwnership -eq "Corporate")'}, [])],
        f"{management}/intents": [({"displayName": "Disk encryption", "templateId": guid(16, 9), "isAssigned": True}, [_include(0)])],
        f"{management}/notificationMessageTemplates": [({"displayName": "Not compliant notice", "defaultLocale": "en-us", "brandingOptions": "includeCompanyLogo"}, [])],
        f"{management}/termsAndConditions": [({"displayName": "Device terms", "title": "Terms of use", "bodyText": "Use this device for work.", "version": 2}, [_include(0)])],
        f"{apps}/targetedManagedAppConfigurations": [({"displayName": "Mail app settings", "version": "1", "deployedAppCount": 1}, [_include(0)])],
        f"{apps}/windowsInformationProtectionPolicies": [({"displayName": "WIP without enrollment", "enforcementLevel": "encryptAndAuditOnly"}, [])],
        f"{apps}/mdmWindowsInformationProtectionPolicies": [({"displayName": "WIP with enrollment", "enforcementLevel": "encryptAuditAndPrompt"}, [])],
        f"{management}/windowsAutopilotDeploymentProfiles": [({"displayName": "Standard deployment", "deviceNameTemplate": "PC-%RAND:4%", "language": "en-US"}, [_include(6)])],
        f"{management}/deviceEnrollmentConfigurations": [({"displayName": "Enrollment status page", "priority": 1, "showInstallationProgress": True}, [_everyone("allLicensedUsers")])],
        f"{management}/windowsFeatureUpdateProfiles": [({"displayName": "Windows 11 24H2", "featureUpdateVersion": "Windows 11, version 24H2"}, [_everyone("allDevices")])],
        f"{management}/windowsQualityUpdatePolicies": [({"displayName": "Hotpatch pilot", "hotpatchEnabled": True, "approvalSettings": [{"windowsQualityUpdateCadence": "monthly", "windowsQualityUpdateCategory": "security", "approvalMethodType": "automatic", "deferredDeploymentInDay": 3}]}, [_include(6)]),
            ({"displayName": "Manual approvals", "hotpatchEnabled": False, "approvalSettings": [{"windowsQualityUpdateCadence": "all", "windowsQualityUpdateCategory": "all", "approvalMethodType": "manual", "deferredDeploymentInDay": 0}]}, [_include(8)])],
        f"{apps}/mobileApps": [
            ({"@odata.type": "#microsoft.graph.win32LobApp", "displayName": "Contoso Browser", "publisher": "Contoso", "isAssigned": True}, [_everyone("allDevices") | {"intent": "required"}]),
            ({"@odata.type": "#microsoft.graph.win32LobApp", "displayName": "Northwind VPN", "publisher": "Northwind", "isAssigned": True}, [_include(0) | {"intent": "available"}]),
        ],
    }
    fixed = {
        f"{management}/deviceCompliancePolicies": 10, f"{management}/deviceHealthScripts": 15,
        f"{management}/assignmentFilters": 17, f"{apps}/mobileApps": 20,
    }
    for kind, (path, records) in enumerate(entries.items(), 100):
        kind = fixed.get(path, kind)
        store[path] = []
        for number, (body, assignments) in enumerate(records):
            record = {"id": guid(kind, number), "description": "Made-up sample item", "createdDateTime": ago(400), "lastModifiedDateTime": ago(30 + number), **body}
            store[path].append(record)
            store[f"{path}/{record['id']}/assignments"] = [{"id": f"{record['id']}_{index}", **item} for index, item in enumerate(assignments)]
    _add_policy_bodies(store)


def _add_policy_bodies(store: dict) -> None:
    def identify(path: str, number: int = 0) -> str:
        return f"{path}/{store[path][number]['id']}"

    choice = "#microsoft.graph.deviceManagementConfigurationChoiceSettingInstance"
    simple = "#microsoft.graph.deviceManagementConfigurationSimpleSettingInstance"
    store[identify("deviceManagement/configurationPolicies") + "/settings"] = [
        {"id": "0", "settingInstance": {"@odata.type": choice, "settingDefinitionId": "device_vendor_msft_policy_config_browser_allowpopups", "choiceSettingValue": {"value": "device_vendor_msft_policy_config_browser_allowpopups_0", "children": []}}},
        {"id": "1", "settingInstance": {"@odata.type": simple, "settingDefinitionId": "device_vendor_msft_policy_config_browser_homepages", "simpleSettingValue": {"value": "https://www.example.com"}}},
    ]
    store[identify("deviceManagement/configurationPolicies", 1) + "/settings"] = [
        {"id": "0", "settingInstance": {"@odata.type": choice, "settingDefinitionId": "vendor_msft_firewall_mdmstore_domainprofile_enablefirewall", "choiceSettingValue": {"value": "vendor_msft_firewall_mdmstore_domainprofile_enablefirewall_true", "children": []}}},
    ]
    template = identify("deviceManagement/groupPolicyConfigurations") + "/definitionValues"
    store[template] = [{"id": "value-1", "enabled": True, "definition": {"displayName": "Block macros from the internet", "categoryPath": "\\Office\\Security"}}]
    store[f"{template}/value-1/presentationValues"] = [{"id": "1", "value": "Enabled for all apps"}]
    store[identify("deviceManagement/intents") + "/settings"] = [{"id": "1", "definitionId": "deviceConfiguration--windows10EndpointProtectionConfiguration_bitLockerEncryptDevice", "valueJson": "true"}]
    store[identify("deviceManagement/notificationMessageTemplates") + "/localizedNotificationMessages"] = [{"id": "1", "locale": "en-us", "subject": "Your device needs attention", "messageTemplate": "Turn on BitLocker."}]
    store[identify("deviceAppManagement/policySets") + "/items"] = [{"id": "1", "displayName": "Contoso Browser", "status": "success"}]
    store[identify("deviceManagement/deviceCompliancePolicies") + "/scheduledActionsForRule"] = [{"ruleName": "Default", "scheduledActionConfigurations": [{"actionType": "block", "gracePeriodHours": 72}]}]
    store["deviceManagement/configurationSettings"] = [
        {"id": f"device_vendor_msft_policy_config_{name.lower()}", "name": name, "displayName": shown, "settingUsage": "configuration"}
        for name, shown in [("AllowTelemetry", "Allow Telemetry"), ("EnableFirewall", "Enable Firewall"), ("AllowPopups", "Allow Pop-ups in the browser"), ("MinimumPINLength", "Minimum PIN Length"), ("AllowRealtimeMonitoring", "Allow Defender Realtime Monitoring")]
    ]


def _add_access(store: dict) -> None:
    store["identity/conditionalAccess/namedLocations"] = [
        {"@odata.type": "#microsoft.graph.countryNamedLocation", "id": guid(80, 0), "displayName": "Allowed countries", "countriesAndRegions": ["US", "CA"], "countryLookupMethod": "clientIpAddress", "modifiedDateTime": ago(100)},
        {"@odata.type": "#microsoft.graph.ipNamedLocation", "id": guid(80, 1), "displayName": "Head office network", "isTrusted": True, "ipRanges": [{"@odata.type": "#microsoft.graph.iPv4CidrRange", "cidrAddress": "203.0.113.0/24"}], "modifiedDateTime": ago(90)},
    ]
    store["policies/authenticationStrengthPolicies"] = [
        {"id": guid(81, 0), "displayName": "Phishing-resistant MFA", "policyType": "builtIn", "allowedCombinations": ["windowsHelloForBusiness", "fido2"], "description": "Passwordless methods that resist phishing", "modifiedDateTime": ago(300)}
    ]
    store["identity/conditionalAccess/authenticationContextClassReferences"] = [{"id": "c1", "displayName": "Sensitive data", "description": "Needs a stronger sign-in", "isAvailable": True}]
    store["roleManagement/directory/roleDefinitions"] = [{"id": "62e90394-69f5-4237-9190-012177145e10", "displayName": "Global Administrator"}, {"id": "3a2c62db-5318-420d-8d74-23affee5d9d5", "displayName": "Intune Administrator"}]
    store["servicePrincipals"] = [
        {"id": guid(82, number), "appId": app, "displayName": name}
        for number, (app, name) in enumerate([(EXCHANGE, "Office 365 Exchange Online"), (SHAREPOINT, "Office 365 SharePoint Online"), (TEAMS, "Microsoft Teams Services"), (guid(83, 0), "Expense Portal")])
    ]
    store["identity/conditionalAccess/policies"] = [
        _access_policy(0, "Require MFA for everyone", "enabled", {"includeUsers": ["All"], "excludeRoles": ["62e90394-69f5-4237-9190-012177145e10"]}, ["All"], ["mfa"]),
        _access_policy(1, "Finance needs a compliant device", "enabled", {"includeGroups": [guid(3, 1)]}, [EXCHANGE, SHAREPOINT], ["compliantDevice", "domainJoinedDevice"]),
        _access_policy(2, "Block other countries", "enabled", {"includeUsers": ["All"]}, ["All"], ["block"], {"includeLocations": ["All"], "excludeLocations": [guid(80, 0)]}),
        _access_policy(3, "Phishing-resistant sign-in for admins", "enabledForReportingButNotEnforced", {"includeGroups": [guid(3, 2)]}, ["All"], [], strength=store["policies/authenticationStrengthPolicies"][0]),
        _access_policy(4, "Old guest rule", "disabled", {"includeUsers": ["GuestsOrExternalUsers"]}, ["All"], ["mfa"]),
    ]
    store["auditLogs/signIns"] = _sign_ins(store)


def _access_policy(number: int, name: str, state: str, users: dict, apps: list[str], controls: list[str], locations: dict | None = None, strength: dict | None = None) -> dict:
    empty = {f"{verb}{kind}": [] for verb in ("include", "exclude") for kind in ("Users", "Groups", "Roles")}
    return {
        "id": guid(84, number), "displayName": name, "state": state, "templateId": None, "createdDateTime": ago(500), "modifiedDateTime": ago(20 + number),
        "conditions": {"users": empty | users, "applications": {"includeApplications": apps, "excludeApplications": [], "includeUserActions": [], "includeAuthenticationContextClassReferences": []}, "locations": locations, "platforms": None, "devices": None, "clientAppTypes": ["all"], "userRiskLevels": [], "signInRiskLevels": []},
        "grantControls": {"operator": "OR", "builtInControls": controls, "authenticationStrength": strength, "termsOfUse": [], "customAuthenticationFactors": []}, "sessionControls": None,
    }


def _sign_ins(store: dict) -> list[dict]:
    events = [(0, 0, 2, EXCHANGE, "success", 0), (0, 0, 300, SHAREPOINT, "success", 0), (1, 1, 3, TEAMS, "success", 0), (1, 1, 1500, EXCHANGE, "failure", 53003), (3, 3, 4000, EXCHANGE, "failure", 53000), (2, 2, 30, TEAMS, "notApplied", 0), (0, 6, 9000, guid(83, 0), "success", 0)]
    names = {app["appId"]: app["displayName"] for app in store["servicePrincipals"]}
    records = []
    for number, (person, device, minutes, app, result, code) in enumerate(events):
        user, machine = store["users"][person], store["devices"][device]
        applied = [] if result == "notApplied" else [{"id": guid(84, 0), "displayName": "Require MFA for everyone", "result": "success", "enforcedGrantControls": ["Mfa"], "enforcedSessionControls": []}]
        if result == "failure":
            applied.append({"id": guid(84, 1), "displayName": "Finance needs a compliant device", "result": "failure", "enforcedGrantControls": ["CompliantDevice"], "enforcedSessionControls": []})
        records.append({
            "id": guid(85, number), "createdDateTime": ago(minutes / 1440), "userId": user["id"], "userDisplayName": user["displayName"], "userPrincipalName": user["userPrincipalName"], "appId": app, "appDisplayName": names[app], "resourceId": app, "resourceDisplayName": names[app],
            "status": {"errorCode": code, "failureReason": "Access was blocked by Conditional Access." if code else "Other.", "additionalDetails": None}, "conditionalAccessStatus": result, "appliedConditionalAccessPolicies": applied,
            "deviceDetail": {"deviceId": machine["deviceId"], "displayName": machine["displayName"], "operatingSystem": "Windows11", "browser": "Edge 131", "isCompliant": machine["isCompliant"], "isManaged": True, "trustType": "Azure AD joined"},
            "clientAppUsed": "Browser", "location": {"city": "Seattle", "state": "Washington", "countryOrRegion": "US"}, "isInteractive": number != 1, "signInEventTypes": ["interactiveUser" if number != 1 else "nonInteractiveUser"], "ipAddress": "203.0.113.20",
        })
    return records


def evaluate_policies(store: dict, body: dict) -> list[dict]:
    user = body["signInIdentity"]["userId"]
    app = body["signInContext"]["includeApplications"][0]
    country = body["signInConditions"].get("country", "")
    groups = {group["id"] for group in store.get(f"users/{user}/transitiveMemberOf", [])}
    results = []
    for policy in store["identity/conditionalAccess/policies"]:
        users, apps = policy["conditions"]["users"], policy["conditions"]["applications"]["includeApplications"]
        applies = ("All" in users["includeUsers"] or bool(groups & set(users["includeGroups"]))) and ("All" in apps or app in apps)
        locations = policy["conditions"]["locations"]
        if locations:
            excluded = [place for place in store["identity/conditionalAccess/namedLocations"] if place["id"] in locations["excludeLocations"]]
            applies = applies and not any(country in place.get("countriesAndRegions", []) for place in excluded)
        results.append({**policy, "policyApplies": applies and policy["state"] != "disabled", "analysisReasons": "notSet"})
    return [result for result in results if result["policyApplies"] or not body["appliedPoliciesOnly"]]


def _add_updates(store: dict) -> None:
    entries = []
    for number, date in enumerate(release_dates()):
        name = f"{date:%Y.%m} B"
        revisions = [
            {
                "id": f"10.0.{build}.{revision(build, number)}", "displayName": f"{date:%Y-%m} update", "releaseDateTime": date.strftime("%Y-%m-%dT%H:%M:%SZ"), "version": version, "product": "Windows 11",
                "osBuild": {"majorVersion": 10, "minorVersion": 0, "buildNumber": build, "updateBuildRevision": revision(build, number)},
            }
            for build, version in ((26100, "24H2"), (22631, "23H2"))
        ]
        entries.append({
            "@odata.type": "#microsoft.graph.windowsUpdates.qualityUpdateCatalogEntry", "id": f"quality-{number}", "displayName": f"{date:%m/%d/%Y} - {name} Security Updates for Windows", "shortName": name,
            "releaseDateTime": date.strftime("%Y-%m-%dT%H:%M:%SZ"), "isExpeditable": True, "qualityUpdateClassification": "security", "qualityUpdateCadence": "monthly", "productRevisions": revisions,
        })
    _add_approvals(store)
    entries += [
        {"@odata.type": "#microsoft.graph.windowsUpdates.featureUpdateCatalogEntry", "id": f"feature-{version}", "displayName": f"Windows 11, version {version}", "version": f"Windows 11, version {version}", "releaseDateTime": ago(days)}
        for version, days in (("23H2", 1100), ("24H2", 800))
    ]
    store["admin/windows/updates/catalog/entries"] = entries
    store["deviceManagement/userExperienceAnalyticsDeviceStartupHistory"] = [
        {"id": f"{number}-{step}", "deviceId": guid(1, number), "startTime": ago(days), "operatingSystemVersion": f"10.0.{build}.{revision(build, release + step)}", "isFeatureUpdate": False}
        for number, (_, system, build, release, *_rest) in enumerate(DEVICES) if build in (26100, 22631)
        for step, days in ((0, 5), (1, 24))
    ]


def _add_approvals(store: dict) -> None:
    items = "deviceManagement/windowsUpdateCatalogItems"
    kind = "microsoft.graph.windowsQualityUpdateCatalogItem"
    policy = store["deviceManagement/windowsQualityUpdatePolicies"][1]["id"]
    store[items] = []
    for number, date in enumerate(release_dates()):
        item = guid(93, number)
        store[items].append({"@odata.type": f"#{kind}", "id": item, "displayName": f"{date:%Y-%m} security update", "releaseDateTime": date.strftime("%Y-%m-%dT%H:%M:%SZ")})
        rows = [{"policyId": policy, "catalogItemId": item, "approvalStatus": "approved"}] if number > 1 else []
        store[f"{items}('{item}')/{kind}/retrieveWindowsQualityUpdateCatalogItemDetails(ids=[])"] = {"value": rows}


def _add_tenant(store: dict) -> None:
    store["me"] = {"id": store["users"][2]["id"], "displayName": "Sample Admin", "userPrincipalName": "sample.admin@example.com"}
    domains = [(TENANT_DOMAIN, True, False), ("example.onmicrosoft.com", False, True)]
    store["organization"] = [{"id": guid(90, 0), "displayName": "Example Company", "verifiedDomains": [{"name": name, "type": "Managed", "isDefault": default, "isInitial": initial, "capabilities": "Email, OfficeCommunicationsOnline"} for name, default, initial in domains]}]
    store["domains"] = [{"id": name, "isVerified": True, "isDefault": default, "isInitial": initial, "isAdminManaged": True, "authenticationType": "Managed", "supportedServices": ["Email"]} for name, default, initial in domains]
    store["applications"] = [
        {"id": guid(91, 0), "appId": guid(83, 0), "displayName": "Expense Portal", "identifierUris": ["https://expenses.example.com"], "web": {"redirectUris": ["https://expenses.example.com/signin"]}, "spa": {"redirectUris": []}, "publicClient": {"redirectUris": []}, "publisherDomain": TENANT_DOMAIN, "signInAudience": "AzureADMyOrg", "createdDateTime": ago(600)},
        {"id": guid(91, 1), "appId": guid(83, 1), "displayName": "Partner Portal", "identifierUris": [], "web": {"redirectUris": ["https://portal.partner.example/signin"]}, "spa": {"redirectUris": []}, "publicClient": {"redirectUris": []}, "publisherDomain": TENANT_DOMAIN, "signInAudience": "AzureADMyOrg", "createdDateTime": ago(200)},
    ]
    store["deviceManagement/auditEvents"] = [
        {"id": guid(92, number), "displayName": name, "componentName": component, "activityType": name, "activityOperationType": operation, "activityResult": "Success", "activityDateTime": ago(days), "category": component, "actor": {"userPrincipalName": "casey.morgan@example.com", "applicationDisplayName": "Microsoft Intune"}, "resources": [{"displayName": target}]}
        for number, (name, component, operation, days, target) in enumerate([("Patch DeviceConfiguration", "DeviceConfiguration", "Patch", 1, "Update ring - Pilot"), ("Create DeviceCompliancePolicy", "Compliance", "Create", 6, "Password compliance"), ("Assign MobileApp", "Application", "Action", 9, "Northwind VPN")])
    ]
    store["deviceManagement/getEffectivePermissions(scope='*')"] = [{"resourceActions": [{"allowedResourceActions": ["Microsoft.Intune_ManagedDevices_Read", "Microsoft.Intune_DeviceConfigurations_Read"]}]}]


def build_reports(store: dict) -> dict[str, list[dict]]:
    policies, settings = [], []
    choices = [(store["deviceManagement/deviceConfigurations"][0], "Microsoft.Management.Services.Api.DeviceConfiguration"), (store["deviceManagement/configurationPolicies"][0], "DeviceManagementConfigurationPolicy"), (store["deviceManagement/groupPolicyConfigurations"][0], "DeviceConfigurationAdmxPolicy")]
    for number, device in enumerate(store["deviceManagement/managedDevices"]):
        for index, (policy, kind) in enumerate(choices):
            status = 5 if number == 1 and index == 1 else 2
            policies.append({"IntuneDeviceId": device["id"], "PolicyName": policy.get("displayName") or policy["name"], "PolicyId": policy["id"], "PolicyStatus": status, "PolicyBaseTypeName": kind, "UserId": ZERO_ID, "PspdpuLastModifiedTimeUtc": ago(2), "UnifiedPolicyType": kind})
            for position, name in enumerate(("Allow pop-ups", "Home page")):
                settings.append({"DeviceId": device["id"], "PolicyId": policy["id"], "UserId": ZERO_ID, "SettingName": name, "SettingStatus": status if position == 0 else 2, "ErrorCode": -2016281112 if status == 5 and position == 0 else 0, "SettingId": f"setting-{position}", "SettingInstanceId": str(position)})
    return {"getConfigurationPoliciesReportForDevice": policies, "getConfigurationSettingsReport": settings}


def build_exports(store: dict) -> dict[str, list[dict[str, str]]]:
    devices = [_export_device(device) for device in store["deviceManagement/managedDevices"]]
    windows = [row for row in devices if row["OS"] == "Windows" and row["DeviceName"] != "SRV-01"]
    configurations, compliance = store["deviceManagement/deviceConfigurations"], store["deviceManagement/deviceCompliancePolicies"]
    reports = {
        "Devices": [{"Device ID": row["DeviceId"], "Device name": row["DeviceName"], "OS": row["OS"], "OS version": row["OSVersion"], "Compliance": row["ComplianceState"], "Primary user UPN": row["UPN"], "Last check-in": row["LastContact"]} for row in devices],
        "DeviceCompliance": [_with_intune_id(row) for row in devices],
        "DeviceNonCompliance": [_with_intune_id(row) for row in devices if row["ComplianceState"] in ("noncompliant", "error", "inGracePeriod")],
        "DeviceInstallStatusByApp": [row | {"ApplicationId": app["id"], "AppName": app["displayName"], "InstallState": "1", "InstallState_loc": "Installed" if index else "Failed"} for app in store["deviceAppManagement/mobileApps"] for index, row in enumerate(windows)],
        "DeviceStatusesByConfigurationProfile": [_with_intune_id(row) | {"PolicyId": policy["id"], "PolicyName": policy["displayName"], "ReportStatus": "2", "ReportStatus_loc": "Succeeded"} for number, policy in enumerate(configurations) for row in windows if number == 0 or (row["DeviceName"] != "PC-1002" and (row["DeviceName"] in ("PC-1001", "PC-1005")) == (number == 1))],
        "DeviceStatusByCompliacePolicyReport": [row | {"AadDeviceId": row["DeviceId"], "PolicyId": policy["id"], "PolicyName": policy["displayName"], "PolicyStatus": "2" if row["ComplianceState"] == "compliant" else "4", "PolicyStatus_loc": "Compliant" if row["ComplianceState"] == "compliant" else "Not compliant"} for policy in compliance for row in windows],
        "DeviceRunStatesByProactiveRemediation": [row | {"PolicyId": script["id"], "Device name": row["DeviceName"], "DetectionScriptStatus": "Without issues" if row["ComplianceState"] == "compliant" else "With issues", "RemediationScriptStatus": "Not run", "PreRemediationDetectionScriptOutput": "Disk status: OK", "ModifiedTime": row["LastContact"]} for script in store["deviceManagement/deviceHealthScripts"] for row in windows],
        "DeviceRunStatesByScript": [row | {"PolicyId": script["id"], "RunState": "success", "ResultMessage": "Time zone set"} for script in store["deviceManagement/deviceManagementScripts"] for row in windows],
        "AppInvAggregate": [{"ApplicationName": name, "ApplicationVersion": version, "ApplicationPublisher": maker, "DeviceCount": str(len(devices))} for name, version, maker in (("Contoso Browser", "131.0", "Contoso"), ("Fabrikam Reader", "24.2", "Fabrikam"))],
        "AppInvRawData": [row | {"ApplicationName": name, "ApplicationVersion": version} for row in devices for name, version in (("Contoso Browser", "131.0"), ("Fabrikam Reader", "24.2"))],
        "DefenderAgents": [row | {"RealTimeProtectionEnabled": str(row["DeviceName"] != "PC-1003"), "SignatureUpdateOverdue": str(row["DeviceName"] == "PC-1006")} for row in windows],
        "UnhealthyDefenderAgents": [row | {"RealTimeProtectionEnabled": str(row["DeviceName"] != "PC-1003"), "SignatureUpdateOverdue": str(row["DeviceName"] == "PC-1006")} for row in windows if row["DeviceName"] in ("PC-1003", "PC-1006")],
        "ActiveMalware": [row | {"MalwareName": "Sample.TestFile", "Severity": "Low", "ExecutionState": "Blocked"} for row in windows if row["DeviceName"] == "PC-1002"],
        "EADeviceScoresV2": [row | {"EndpointAnalyticsScore": str(60 + number * 5), "StartupPerformanceScore": str(70 + number * 3)} for number, row in enumerate(windows)],
        "EAStartupPerfDevicePerformanceV2": [row | {"CoreBootTimeInMs": str(21000 + number * 1500), "CoreLoginTimeInMs": str(12000 + number * 900)} for number, row in enumerate(windows)],
        "FeatureUpdateDeviceState": [row | {"PolicyId": profile["id"], "PolicyName": profile["displayName"], "CurrentDeviceUpdateStatus": "OfferReady", "CurrentDeviceUpdateStatus_loc": "Offer ready"} for profile in store["deviceManagement/windowsFeatureUpdateProfiles"] for row in windows],
        "ConfigurationPolicyAggregate": [{"PolicyId": policy["id"], "PolicyName": policy["displayName"], "NumberOfCompliantDevices": "6", "NumberOfErrorDevices": "1"} for policy in configurations],
        "DeviceConfigurationPolicyStatuses": [_with_intune_id(row) | {"PolicyId": configurations[0]["id"], "PolicyName": "Windows restrictions", "PolicyStatus_loc": "Succeeded"} for row in windows],
        "ADMXSettingsByDeviceByPolicy": [row | {"PolicyId": store["deviceManagement/groupPolicyConfigurations"][0]["id"], "SettingName": "Block macros from the internet", "SettingStatus_loc": "Succeeded"} for row in windows],
        "PerSettingDeviceSummaryByConfigurationPolicy": [{"PolicyId": store["deviceManagement/configurationPolicies"][0]["id"], "SettingName": "Allow pop-ups", "NumberOfCompliantDevices": "6", "NumberOfErrorDevices": "1"}],
        "DeviceStatusSummaryByCompliancePolicySettingsReportV3": [{"PolicyId": compliance[0]["id"], "SettingName": "BitLocker", "NumberOfCompliantDevices": "4", "NumberOfNonCompliantDevices": "3"}],
    }
    reports["DevicesWithInventory"] = [row | {"Total storage": "512 GB", "Encrypted": "True"} for row in reports["Devices"]]
    reports["AppInvByDevice"] = reports["AppInvRawData"]
    per_setting = [row | {"AadDeviceId": row["EntraId"], "PolicyId": compliance[0]["id"], "PolicyName": compliance[0]["displayName"], "SettingName": setting, "SettingStatus_loc": "Not compliant" if setting == "BitLocker" and row["ComplianceState"] in ("noncompliant", "inGracePeriod", "error") else "Compliant"} for setting in ("BitLocker", "Secure Boot") for row in windows]
    reports["DevicePolicySettingsComplianceReport"] = per_setting
    reports["DeviceStatusByCompliancePolicySettingReportV3"] = per_setting
    return reports


def _export_device(device: dict) -> dict[str, str]:
    return {"DeviceId": device["id"], "EntraId": device["azureADDeviceId"], "DeviceName": device["deviceName"], "UPN": device["userPrincipalName"], "OS": device["operatingSystem"], "OSVersion": device["osVersion"], "ComplianceState": device["complianceState"], "LastContact": device["lastSyncDateTime"]}


def _with_intune_id(row: dict[str, str]) -> dict[str, str]:
    return {"IntuneDeviceId": row["DeviceId"], "AadDeviceId": row["EntraId"], **{name: value for name, value in row.items() if name != "DeviceId"}}
