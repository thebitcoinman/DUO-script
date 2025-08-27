import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import sys
from decimal import Decimal, getcontext, InvalidOperation
import time
import json
import datetime
import os
import traceback

# Set high precision for Decimal calculations
getcontext().prec = 28

# ================= Configuration =================
# Main Hive Blockchain API Node
HIVE_API_URL = "https://api.hive.blog"

# List of Hive Engine API endpoints. The script will try them in order.
HE_API_ENDPOINTS = [
    "https://api.hive-engine.com/rpc/contracts",
    "https://engine.rishipanthee.com/contracts",
    "https://herpc.dtools.dev/contracts",
    "https://api.primersion.com/contracts",
]

# Target Token and Account for HP lookup
TOKEN_SYMBOL = "DUO"
HP_TARGET_ACCOUNT = "duo-curator"

# Exclusion List (Fixed)
EXCLUSION_LIST = [
    "duo-tip",
    "duo-curator",
    "duo-promo",
    "duo-sales",
    "bitcoinman",
    "thebighigg",
    "bulliontools",
]

# Output filename
OUTPUT_FILENAME = f"{TOKEN_SYMBOL}_Ratio_Report.txt"
# =================================================

ZERO = Decimal("0")

# Global buffer to store log messages for the final report
LOG_BUFFER = []

# --- Utility Functions ---

def log(message):
    """Prints a message to the console and adds it to the log buffer."""
    print(message)
    # Add timestamp to the log buffer entry
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    LOG_BUFFER.append(f"[{timestamp}] {message}")

def exit_script(success=False):
    """Handles script exit, ensuring the console stays open for the user."""
    if success:
        print("\nProcess finished successfully.")
    else:
        print("\nProcess failed. Check the report file for details.")
    
    # Pause execution so the user can read the message when double-clicking the script
    input("Press Enter to close...")
    sys.exit(0 if success else 1)

def create_robust_session():
    """Creates a requests session configured with automatic retries."""
    session = requests.Session()
    # Retry strategy: Retry 5 times with backoff factor.
    retry_strategy = Retry(
        total=5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "POST", "OPTIONS"],
        backoff_factor=1
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session

# Initialize the robust session globally
SESSION = create_robust_session()

# --- File Handling Functions ---

def get_script_directory():
    """Determines the directory where the script or executable is located."""
    if getattr(sys, 'frozen', False):
        # If the application is run as a bundle (e.g., PyInstaller executable)
        return os.path.dirname(sys.executable)
    else:
        # If the application is run as a normal Python script
        # Use a fallback if __file__ is not defined (e.g. interactive mode)
        try:
            return os.path.dirname(os.path.abspath(__file__))
        except NameError:
            return os.getcwd()


def save_report(report_content):
    """Saves the report content and the logs to a text file in the script's directory."""
    script_dir = get_script_directory()
    file_path = os.path.join(script_dir, OUTPUT_FILENAME)
    
    try:
        with open(file_path, 'w') as f:
            f.write(report_content)
            f.write("\n\n" + "="*50 + "\n")
            f.write("--- Execution Log & Troubleshooting ---\n")
            f.write("\n".join(LOG_BUFFER))
            
        # Use print() here instead of log() so the success message isn't duplicated in the logs
        print(f"\nSuccessfully saved report to:\n{file_path}")
        return True
    except IOError as e:
        log(f"\nError saving report to file: {e}")
        # If saving fails, print the report to the console as a fallback
        print("\n--- Fallback Report ---")
        print(report_content)
        return False

# --- Hive Blockchain Functions ---

def make_hive_api_request(method, params=None):
    """Helper function to send requests to the Hive Blockchain API using the robust session."""
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params or [],
        "id": 1
    }
    try:
        response = SESSION.post(HIVE_API_URL, json=payload, timeout=20)
        response.raise_for_status()
        data = response.json()
        
        if 'result' in data:
            return data['result']
        else:
            log(f"Error: Hive API response missing 'result' field for method {method}.")
            return None
            
    except requests.exceptions.RequestException as e:
        log(f"Error connecting to Hive API ({HIVE_API_URL}) after retries: {e}")
        return None
    except json.JSONDecodeError:
        log(f"Error: Received non-JSON response from Hive API.")
        return None

def get_hive_per_vest_ratio():
    """Calculates the current HIVE per VEST ratio from chain properties."""
    log(f"Fetching dynamic global properties from {HIVE_API_URL}...")
    properties = make_hive_api_request("condenser_api.get_dynamic_global_properties")
    
    if not properties:
        return None

    try:
        total_vesting_shares = Decimal(properties['total_vesting_shares'].split()[0])
        total_vesting_fund_hive = Decimal(properties['total_vesting_fund_hive'].split()[0])
        
        if total_vesting_shares == ZERO:
            log("Error: Chain reported zero total vesting shares.")
            return None
            
        return total_vesting_fund_hive / total_vesting_shares
        
    except (KeyError, InvalidOperation, IndexError) as e:
        log(f"Error processing global properties: {e}")
        return None

def get_account_hp(account_name, hive_per_vest):
    """Fetches account data and calculates effective Hive Power."""
    log(f"Fetching account data for @{account_name}...")
    accounts = make_hive_api_request("condenser_api.get_accounts", [[account_name]])
    
    if not isinstance(accounts, list) or not accounts:
        log(f"Error: Account @{account_name} not found or API failed.")
        return None

    account_data = accounts[0]

    try:
        vesting_shares = Decimal(account_data['vesting_shares'].split()[0])
        received_vesting_shares = Decimal(account_data['received_vesting_shares'].split()[0])
        delegated_vesting_shares = Decimal(account_data['delegated_vesting_shares'].split()[0])

        # Effective VESTS = Owned + Received - Delegated Out
        effective_vests = vesting_shares + received_vesting_shares - delegated_vesting_shares
        effective_hp = effective_vests * hive_per_vest
        return effective_hp

    except (KeyError, InvalidOperation, IndexError) as e:
        log(f"Error processing account data for @{account_name}: {e}")
        return None

# --- Hive Engine Functions ---

def fetch_rich_list(symbol):
    """
    Fetches the complete rich list from Hive Engine API. 
    Combines automatic retries with endpoint rotation.
    """
    log(f"\nFetching {symbol} rich list from Hive Engine API...")

    for endpoint in HE_API_ENDPOINTS:
        log(f"Attempting to use endpoint: {endpoint}")
        rich_list = []
        offset = 0
        limit = 1000
        success = True

        while True:
            payload = {
                "method": "find",
                "jsonrpc": "2.0",
                "params": {
                    "contract": "tokens",
                    "table": "balances",
                    "query": {"symbol": symbol},
                    "limit": limit,
                    "offset": offset,
                    "indexes": []
                },
                "id": 1
            }

            try:
                # Increased timeout for HE (30s)
                response = SESSION.post(endpoint, json=payload, timeout=30)
                response.raise_for_status() 
                
                data = response.json()

                if 'result' in data and data['result'] is not None:
                    results = data['result']
                    
                    if not isinstance(results, list):
                            log(f"Error: API returned unexpected data type from {endpoint}.")
                            success = False
                            break
                            
                    if not results:
                        break
                    
                    rich_list.extend(results)
                    offset += limit
                    # Use print() here, not log(), to show progress without cluttering the saved logs
                    print(f"Progress: Retrieved {len(rich_list)} accounts...")

                    time.sleep(0.1) # Respect API rate limits
                else:
                    log(f"Error: Unexpected API response format (missing 'result') from {endpoint}.")
                    success = False
                    break

            except requests.exceptions.RequestException as e:
                log(f"Endpoint {endpoint} failed after internal retries. Details: {e}")
                success = False
                break
            except json.JSONDecodeError:
                log(f"Error: Received non-JSON response from {endpoint}.")
                success = False
                break

        if success:
            log(f"Successfully fetched {len(rich_list)} accounts using {endpoint}.")
            return rich_list

    log("Error: All Hive Engine API endpoints failed to retrieve the rich list.")
    return None

# --- Calculation and Formatting Functions ---

def perform_calculations(rich_list, hp_value):
    """
    Calculates the supplies and ratio based on the exclusion list and HP value.
    """
    log("Starting calculations...")
    grand_total_supply = ZERO
    excluded_supply = ZERO

    for account_data in rich_list:
        account_name = account_data.get('account')
        
        try:
            # Total = Liquid + Staked + Pending Unstake
            balance = Decimal(account_data.get('balance') or '0')
            stake = Decimal(account_data.get('stake') or '0')
            pending_unstake = Decimal(account_data.get('pendingUnstake') or '0')
        except InvalidOperation:
            log(f"Warning: Invalid balance data format for account {account_name}. Skipping account.")
            continue

        total_value = balance + stake + pending_unstake

        grand_total_supply += total_value

        if account_name in EXCLUSION_LIST:
            excluded_supply += total_value

    final_circulating_supply = grand_total_supply - excluded_supply
    
    if final_circulating_supply < ZERO:
        final_circulating_supply = ZERO

    # <<< MODIFICATION START >>>
    if final_circulating_supply > ZERO:
        # Changed from (supply / hp) to (hp / supply)
        ratio = hp_value / final_circulating_supply 
    else:
        # Updated log message for clarity
        log("Warning: Calculated circulating DUO supply is zero. Ratio will be 0.")
        ratio = ZERO
    # <<< MODIFICATION END >>>

    return grand_total_supply, excluded_supply, final_circulating_supply, ratio

def generate_report(grand_total, excluded, circulating, ratio, hp_value):
    """
    Formats the final report string.
    """
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    report = []
    report.append(f"DUO Ratio Analysis Report")
    report.append(f"Generated on: {timestamp}")
    report.append("=" * 50 + "\n")

    # Displaying HP with 3 decimal places (standard for Hive)
    report.append(f"Provided HP (Auto-fetched from @{HP_TARGET_ACCOUNT}): {hp_value:,.3f}\n") 
    
    report.append("Supply Calculation")
    # Displaying token supply with 8 decimal places for precision
    report.append(f"Grand Total Supply (Liquid + Staked): {grand_total:,.8f}") 
    report.append(f"Excluded Supply (Sum of excluded accounts): {excluded:,.8f}")
    report.append(f"Final Circulating Supply (for ratio): {circulating:,.8f}\n")
    
    report.append("Final Ratio")
    # <<< MODIFICATION START >>>
    # Quantize ensures the ratio is strictly rounded and formatted to 4 decimal places
    # Changed the text label from "DUO per HP" to "HP per DUO"
    report.append(f"{ratio.quantize(Decimal('0.0001'))} HP per DUO")
    # <<< MODIFICATION END >>>

    return "\n".join(report)

# --- Main Execution ---

if __name__ == "__main__":
    try:
        log("Starting DUO Analysis Tool...")

        # 1. Get the current HIVE/VEST ratio
        hive_per_vest = get_hive_per_vest_ratio()
        if hive_per_vest is None:
            save_report("Analysis Failed during HIVE/VEST ratio fetch.")
            exit_script(success=False)

        # 2. Get the HP of the target account
        hp_value_to_check = get_account_hp(HP_TARGET_ACCOUNT, hive_per_vest)
        if hp_value_to_check is None:
            save_report("Analysis Failed during account HP fetch.")
            exit_script(success=False)
            
        log(f"Calculated effective HP for @{HP_TARGET_ACCOUNT}: {hp_value_to_check:.3f}")

        # 3. Fetch the token rich list (Robustly)
        data = fetch_rich_list(TOKEN_SYMBOL)
        
        if data is None:
            save_report("Analysis Failed during rich list fetch.")
            exit_script(success=False)

        # 4. Perform calculations
        gt, es, fcs, r = perform_calculations(data, hp_value_to_check)
        
        # 5. Generate the report
        final_report = generate_report(gt, es, fcs, r, hp_value_to_check)
        
        # 6. Save the report to the text file (includes logs)
        save_report(final_report)

        # 7. Exit gracefully
        exit_script(success=True)

    except Exception as e:
        # Catch any unexpected errors during execution
        log(f"\nAn unexpected error occurred: {e}")
        log("Traceback:\n" + traceback.format_exc())
        save_report("Analysis Failed due to an unexpected error. See logs below.")
        exit_script(success=False)