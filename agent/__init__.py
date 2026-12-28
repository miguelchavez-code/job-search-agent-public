"""Job search agent: finds verified postings, scores them, drafts tailored resumes, renders PDFs."""

import warnings

# The Playwright base image ships Python 3.10. Google's libraries still work on it but print a
# FutureWarning on every run. Silence only that notice; upgrade the base image to move past it.
warnings.filterwarnings("ignore", category=FutureWarning, module=r"google\..*")
